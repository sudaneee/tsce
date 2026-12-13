"""
Academic rules in one place: attendance rate, results summary and certificate
eligibility. Used by the student portal (and by the staff academics tools).
"""
from dataclasses import dataclass, field
from urllib.parse import quote

import segno
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.comms.models import Notification
from apps.comms.services import notify
from apps.core.exceptions import ServiceError
from apps.core.models import Sequence

from .grading import grade_for
from .models import AttendanceRecord, AttendanceSession, Certificate, Enrollment, Result

MIN_ATTENDANCE_PCT = 75
PASS_AVERAGE = 50


@dataclass
class AttendanceSummary:
    records: list = field(default_factory=list)
    present: int = 0
    late: int = 0
    absent: int = 0

    @property
    def total(self) -> int:
        return len(self.records)

    @property
    def rate(self) -> int:
        """Present and late both count as attended."""
        return round((self.present + self.late) / self.total * 100) if self.total else 0


def attendance(enrollment: Enrollment) -> AttendanceSummary:
    recs = list(enrollment.attendance.select_related("session__module").order_by("session__date"))
    s = AttendanceSummary(records=recs)
    for r in recs:
        if r.status == AttendanceRecord.Status.PRESENT:
            s.present += 1
        elif r.status == AttendanceRecord.Status.LATE:
            s.late += 1
        else:
            s.absent += 1
    return s


@dataclass
class ResultsSummary:
    records: list
    withheld: bool          # fees not cleared: the student can't see scores yet

    @property
    def average(self) -> int:
        return round(sum(r.score for r in self.records) / len(self.records)) if self.records else 0

    @property
    def grade(self) -> str:
        return grade_for(self.average) if self.records else "—"

    @property
    def best(self):
        return max(self.records, key=lambda r: r.score, default=None)


def results(enrollment: Enrollment) -> ResultsSummary:
    """Published results only; withheld from the student until the programme fee is paid in full."""
    recs = list(enrollment.results.filter(status=Result.Status.PUBLISHED).select_related("module").order_by("assessed_on", "module__order"))
    return ResultsSummary(records=recs, withheld=not enrollment.fees_cleared)


@dataclass
class Check:
    label: str
    ok: bool
    value: str


def certificate_status(enrollment: Enrollment) -> dict:
    """{'state': Issued | Revoked | Eligible | In Progress, 'checks': [...], 'certificate': … or None}"""
    try:
        cert = enrollment.certificate
    except Certificate.DoesNotExist:
        cert = None
    att, res = attendance(enrollment), results(enrollment)
    app = enrollment.application
    checks = [
        Check("All modules completed", enrollment.progress >= 100, f"{enrollment.progress}%"),
        Check(f"Attendance of at least {MIN_ATTENDANCE_PCT}%", att.total > 0 and att.rate >= MIN_ATTENDANCE_PCT, f"{att.rate}%"),
        Check(f"Assessment average of {PASS_AVERAGE}% or more", bool(res.records) and res.average >= PASS_AVERAGE,
              f"{res.average}%" if res.records else "—"),
        Check("Programme fees fully paid", enrollment.fees_cleared, app.payment_status),
    ]
    if cert and cert.status == Certificate.Status.ISSUED and enrollment.fees_cleared:
        state = "Issued"
    elif cert and cert.status == Certificate.Status.REVOKED:
        state = "Revoked"
    else:
        state = "Eligible" if all(c.ok for c in checks) else "In Progress"
    return {"state": state, "checks": checks, "certificate": cert if state == "Issued" else None}


# ---------------------------------------------------------------------------
# Staff actions: attendance, results, progress, certificates
# ---------------------------------------------------------------------------
def roster(programme, cohort):
    """The enrolments a class register / gradebook covers (everyone not withdrawn)."""
    return (Enrollment.objects.filter(programme=programme, cohort=cohort).exclude(status=Enrollment.Status.WITHDRAWN)
            .select_related("student", "application").order_by("student__first_name", "student__last_name"))


def record_attendance(programme, cohort, day, marks: dict, by, module=None):
    """
    Save one class register. `marks` maps enrollment id → Present/Late/Absent;
    enrolments left out keep whatever they had. Returns the session.
    """
    valid = set(AttendanceRecord.Status.values)
    allowed = set(roster(programme, cohort).values_list("pk", flat=True))
    marks = {int(k): v for k, v in marks.items() if v}
    if any(v not in valid for v in marks.values()) or not set(marks) <= allowed:
        raise ServiceError("The register has an unknown student or mark.")
    if not marks:
        raise ServiceError("Mark at least one student before saving.")
    with transaction.atomic():
        session, _ = AttendanceSession.objects.get_or_create(programme=programme, cohort=cohort, date=day,
                                                             defaults={"module": module, "recorded_by": by})
        session.module, session.recorded_by = module or session.module, by
        session.save(update_fields=["module", "recorded_by"])
        for eid, status in marks.items():
            AttendanceRecord.objects.update_or_create(session=session, enrollment_id=eid, defaults={"status": status})
    return session


def save_results(module, entries: dict, by, *, kind, assessed_on, publish: bool):
    """
    Gradebook for one module. `entries` maps enrollment id → score (0–100) or None
    (blank: leave as is). Returns how many were saved. Publishing notifies the student.
    """
    if kind not in Result.Type.values:
        raise ServiceError("Choose the assessment type.")
    allowed = {e.pk: e for e in Enrollment.objects.filter(programme=module.programme).select_related("student")}
    saved = 0
    with transaction.atomic():
        for eid, score in entries.items():
            if score is None:
                continue
            if eid not in allowed or not 0 <= score <= 100:
                raise ServiceError("Scores must be between 0 and 100.")
            res, _ = Result.objects.get_or_create(enrollment_id=eid, module=module, defaults={
                "type": kind, "score": score, "assessed_on": assessed_on, "recorded_by": by})
            newly_published = publish and res.status != Result.Status.PUBLISHED
            res.type, res.score, res.assessed_on, res.recorded_by = kind, score, assessed_on, by
            if publish:
                res.status = Result.Status.PUBLISHED
                res.published_at = res.published_at or timezone.now()
            res.save()
            saved += 1
            if newly_published:
                st = allowed[eid].student
                notify(st.account, "New result published", f"{st.full_name}: {module.title} — {score}%.",
                       Notification.Type.RESULT, link=f"/student/{st.pk}/results/")
    return saved


def set_progress(enrollment: Enrollment, pct: int):
    if not 0 <= pct <= 100:
        raise ServiceError("Progress must be between 0 and 100.")
    if enrollment.progress != pct:
        enrollment.progress = pct
        enrollment.save(update_fields=["progress", "updated_at"])


def issue_certificate(enrollment: Enrollment, by) -> Certificate:
    """Issue (or reinstate a revoked) certificate once every requirement is met."""
    with transaction.atomic():
        enrollment = Enrollment.objects.select_for_update().select_related("student", "application", "programme").get(pk=enrollment.pk)
        status = certificate_status(enrollment)
        if status["state"] == "Issued":
            raise ServiceError("A certificate has already been issued.", code="already_issued")
        if not all(c.ok for c in status["checks"]):
            missing = ", ".join(c.label.lower() for c in status["checks"] if not c.ok)
            raise ServiceError(f"Not eligible yet: {missing}.", code="not_eligible")
        now = timezone.now()
        cert = Certificate.objects.filter(enrollment=enrollment).first()
        if cert:  # previously revoked: reinstate with the same number
            cert.status, cert.issued_at, cert.issued_by, cert.revoked_at, cert.revoked_reason = \
                Certificate.Status.ISSUED, now, by, None, ""
            cert.save()
        else:
            cert = Certificate.objects.create(
                number=f"TSCE/CERT/{timezone.localdate().year}/{Sequence.next('cert'):05d}",
                enrollment=enrollment, issued_at=now, issued_by=by)
        if enrollment.status == Enrollment.Status.ACTIVE:
            enrollment.status = Enrollment.Status.COMPLETED
            enrollment.save(update_fields=["status", "updated_at"])
    st = enrollment.student
    notify(st.account, "Certificate issued",
           f"{st.full_name}'s certificate for {enrollment.programme.name} has been issued ({cert.number}).",
           Notification.Type.CERTIFICATE, link=f"/student/{st.pk}/certificate/", email=True)
    return cert


def revoke_certificate(cert: Certificate, reason: str, by) -> Certificate:
    reason = (reason or "").strip()
    if not reason:
        raise ServiceError("Give a reason for revoking the certificate.", field="reason")
    if cert.status == Certificate.Status.REVOKED:
        raise ServiceError("This certificate is already revoked.")
    cert.status, cert.revoked_at, cert.revoked_reason = Certificate.Status.REVOKED, timezone.now(), reason[:300]
    cert.save(update_fields=["status", "revoked_at", "revoked_reason"])
    return cert


def verify_url(number: str) -> str:
    """The public page a certificate's QR code opens."""
    return f"{settings.SITE_URL.rstrip('/')}/pages/verify.html?no={quote(number, safe='')}"


def qr_svg(data: str) -> str:
    """An inline SVG QR code (no external service)."""
    return segno.make(data, error="m").svg_inline(scale=4, border=2, dark="#0B1D55")
