"""
Staff academics: the class register (attendance), the gradebook (assessments),
certificates (progress, issue, revoke) and the printable certificate with its
verification QR code. Instructors have no login, so staff enter all of this.
"""
from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.academics import services as academics
from apps.academics.models import AttendanceRecord, AttendanceSession, Certificate, Enrollment, Result
from apps.core.exceptions import ServiceError
from apps.core.models import SiteSettings
from apps.programmes.models import Cohort, Programme

from .common import error_text
from .staff import shell, staff_required
from .student import portal_required


def _class(request):
    """The programme + cohort picked in the filter bar, with sensible defaults."""
    src = request.POST if request.method == "POST" else request.GET
    cohorts = list(Cohort.objects.all())
    cohort = next((c for c in cohorts if str(c.pk) == src.get("cohort")), None)
    if cohort is None:
        current = SiteSettings.load().current_cohort
        cohort = next((c for c in cohorts if current and c.pk == current.pk), cohorts[0] if cohorts else None)
    programmes = list(Programme.objects.annotate(n=Count("enrollments", filter=Q(enrollments__cohort=cohort))).order_by("name"))
    programme = next((p for p in programmes if p.slug == src.get("programme")), None)
    if programme is None:
        programme = next((p for p in programmes if p.n), programmes[0] if programmes else None)
    return {"cohorts": cohorts, "cohort": cohort, "programmes": programmes, "programme": programme}


def _back(view, **params):
    return redirect(f"{view}?{urlencode({k: v for k, v in params.items() if v not in (None, '')})}")


def _day(value, default=None):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Attendance
# ---------------------------------------------------------------------------
@staff_required
def attendance(request):
    c = _class(request)
    programme, cohort = c["programme"], c["cohort"]
    src = request.POST if request.method == "POST" else request.GET
    day = _day(src.get("date"), timezone.localdate())
    if request.method == "POST" and programme and cohort:
        if day > timezone.localdate():
            messages.error(request, "Attendance can't be recorded for a future date.")
        else:
            module = programme.modules.filter(pk=request.POST.get("module") or 0).first()
            marks = {k[5:]: v for k, v in request.POST.items() if k.startswith("mark-")}
            try:
                session = academics.record_attendance(programme, cohort, day, marks, request.user, module=module)
                messages.success(request, f"Attendance for {day:%d %b %Y} saved — {session.records.count()} students marked.")
            except (ServiceError, ValueError) as exc:
                messages.error(request, error_text(exc) if isinstance(exc, ServiceError) else "The register could not be read.")
        return _back("/staff/attendance/", programme=programme.slug, cohort=cohort.pk, date=day.isoformat())

    rows, sessions, session = [], [], None
    if programme and cohort:
        session = AttendanceSession.objects.filter(programme=programme, cohort=cohort, date=day).select_related("module").first()
        marks = {r.enrollment_id: r.status for r in session.records.all()} if session else {}
        for e in academics.roster(programme, cohort):
            s = academics.attendance(e)
            rows.append({"e": e, "mark": marks.get(e.pk, "" if session else "Present"), "rate": s.rate, "total": s.total})
        sessions = (AttendanceSession.objects.filter(programme=programme, cohort=cohort).select_related("module")
                    .annotate(present=Count("records", filter=Q(records__status__in=["Present", "Late"])), marked=Count("records"))[:30])
    return render(request, "web/staff/attendance.html", shell(
        request, "attendance", "Attendance", "Class register", **c, day=day, today=timezone.localdate(), rows=rows,
        session=session, sessions=sessions, statuses=AttendanceRecord.Status.values,
        modules=programme.modules.all() if programme else [], minimum=academics.MIN_ATTENDANCE_PCT))


# ---------------------------------------------------------------------------
# Assessments (gradebook)
# ---------------------------------------------------------------------------
@staff_required
def assessments(request):
    c = _class(request)
    programme, cohort = c["programme"], c["cohort"]
    src = request.POST if request.method == "POST" else request.GET
    modules = list(programme.modules.all()) if programme else []
    module = next((m for m in modules if str(m.pk) == src.get("module")), modules[0] if modules else None)
    if request.method == "POST" and module and cohort:
        entries = {}
        try:
            for k, v in request.POST.items():
                if k.startswith("score-"):
                    entries[int(k[6:])] = int(v) if v.strip() else None
            n = academics.save_results(module, entries, request.user, kind=request.POST.get("type", ""),
                                       assessed_on=_day(request.POST.get("assessed_on"), timezone.localdate()),
                                       publish=request.POST.get("action") == "publish")
            word = "saved and published" if request.POST.get("action") == "publish" else "saved as draft"
            messages.success(request, f"{n} result{'s' if n != 1 else ''} for {module.title} {word}." if n
                             else "Nothing to save — enter at least one score.")
        except ValueError:
            messages.error(request, "Scores must be whole numbers between 0 and 100.")
        except ServiceError as exc:
            messages.error(request, error_text(exc))
        return _back("/staff/assessments/", programme=programme.slug, cohort=cohort.pk, module=module.pk)

    rows = []
    if module and cohort:
        existing = {r.enrollment_id: r for r in Result.objects.filter(module=module, enrollment__cohort=cohort)}
        rows = [{"e": e, "r": existing.get(e.pk)} for e in academics.roster(programme, cohort)]
    kind = next((r["r"].type for r in rows if r["r"]), Result.Type.TEST)
    return render(request, "web/staff/assessments.html", shell(
        request, "assessments", "Assessments", "Gradebook", **c, modules=modules, module=module, rows=rows,
        types=Result.Type.values, kind=kind, today=timezone.localdate()))


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------
@staff_required
def certificates(request):
    c = _class(request)
    programme, cohort = c["programme"], c["cohort"]
    if request.method == "POST" and programme and cohort:
        action = request.POST.get("action")
        try:
            if action == "progress":
                n = 0
                for e in academics.roster(programme, cohort):
                    v = request.POST.get(f"progress-{e.pk}", "").strip()
                    if v and int(v) != e.progress:
                        academics.set_progress(e, int(v))
                        n += 1
                messages.success(request, f"Progress updated for {n} student{'s' if n != 1 else ''}." if n else "No changes to save.")
            elif action == "issue":
                e = get_object_or_404(Enrollment, pk=request.POST.get("enrollment"), programme=programme, cohort=cohort)
                cert = academics.issue_certificate(e, request.user)
                messages.success(request, f"Certificate {cert.number} issued to {e.student.full_name}.")
            elif action == "revoke":
                cert = get_object_or_404(Certificate, pk=request.POST.get("certificate"))
                academics.revoke_certificate(cert, request.POST.get("reason", ""), request.user)
                messages.warning(request, f"Certificate {cert.number} revoked.")
            else:
                messages.error(request, "Unknown action.")
        except ValueError:
            messages.error(request, "Progress must be a whole number between 0 and 100.")
        except ServiceError as exc:
            messages.error(request, error_text(exc))
        return _back("/staff/certificates/", programme=programme.slug, cohort=cohort.pk)

    rows = []
    if programme and cohort:
        for e in academics.roster(programme, cohort).select_related("certificate"):
            st = academics.certificate_status(e)
            rows.append({"e": e, "state": st["state"], "checks": st["checks"], "cert": getattr(e, "certificate", None)})
    counts = {s.replace(" ", "_").lower(): sum(1 for r in rows if r["state"] == s) for s in ("Issued", "Eligible", "In Progress", "Revoked")}
    recent = Certificate.objects.select_related("enrollment__student", "enrollment__programme")[:10]
    return render(request, "web/staff/certificates.html", shell(
        request, "certificates", "Certificates", "Completion & issuing", **c, rows=rows, counts=counts, recent=recent,
        minimum=academics.MIN_ATTENDANCE_PCT, pass_mark=academics.PASS_AVERAGE))


# ---------------------------------------------------------------------------
# The printable certificate. Two addresses, both under paths nginx already sends
# to Django: /staff/certificates/print/<number>/ and /student/<pk>/certificate/print/.
# ---------------------------------------------------------------------------
def _render_certificate(request, cert, back):
    url = academics.verify_url(cert.number)
    e = cert.enrollment
    return render(request, "web/certificate.html", {
        "cert": cert, "student": e.student, "enrollment": e, "programme": e.programme,
        "site": SiteSettings.load(), "verify_url": url, "qr": academics.qr_svg(url), "back": back})


@staff_required
def certificate_print(request, number):
    cert = get_object_or_404(Certificate.objects.select_related(
        "enrollment__student", "enrollment__programme", "enrollment__cohort"), number=number)
    return _render_certificate(request, cert, "/staff/certificates/")


@portal_required
def student_certificate_print(request, student, enrollment):
    """The student's (or parent's) own copy: only once issued and the fees are cleared."""
    status = academics.certificate_status(enrollment)
    if status["state"] != "Issued":
        raise Http404
    return _render_certificate(request, status["certificate"], f"/student/{student.pk}/certificate/")
