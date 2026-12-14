"""Staff academics: attendance register, gradebook, certificates (issue/revoke) and the QR-coded certificate."""
from datetime import date, timedelta
from urllib.parse import quote

from django.test import override_settings
from django.utils import timezone

from apps.academics.models import AttendanceRecord, AttendanceSession, Certificate, Result
from apps.accounts.models import User
from apps.comms.models import Notification

from .test_student import StudentPortalTestCase
from .tests import PW, on


@override_settings(SITE_URL="https://tsce.example")
class StaffAcademicsTests(StudentPortalTestCase):
    def setUp(self):
        super().setUp()
        self.today.stop()  # classes ran Oct–Dec; "today" is after them
        self.today = on(date(2026, 12, 18))
        self.today.start()
        self.staff = User.objects.create_user("rabi@tsce.edu.ng", PW, full_name="Rabi Isa", role="staff",
                                              email_verified_at=timezone.now())
        self.programme, self.cohort = self.enrollment.programme, self.enrollment.cohort
        self.cls = {"programme": self.programme.slug, "cohort": self.cohort.pk}
        self.client.force_login(self.staff)

    def take_register(self, day, status="Present"):
        return self.client.post("/staff/attendance/", {**self.cls, "date": day.isoformat(), f"mark-{self.enrollment.pk}": status})

    def make_eligible(self):
        for i in range(4):
            self.take_register(date(2026, 10, 12) + timedelta(days=i))
        for m in self.programme.modules.all():
            self.client.post("/staff/assessments/", {**self.cls, "module": m.pk, "type": "Module Test",
                                                     "assessed_on": "2026-11-01", f"score-{self.enrollment.pk}": "72",
                                                     "action": "publish"})
        self.client.post("/staff/certificates/", {**self.cls, "action": "progress", f"progress-{self.enrollment.pk}": "100"})

    def test_pages_open_from_the_sidebar(self):
        page = self.client.get("/staff/")
        for url in ("/staff/attendance/", "/staff/assessments/", "/staff/certificates/"):
            self.assertContains(page, f'href="{url}"')
            self.assertContains(self.client.get(url), "Aisha Garba")
        self.assertEqual(self.client.get("/pages/staff/certificates.html")["Location"], "/staff/certificates/")
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/staff/attendance/")["Location"], "/my-applications/")

    def test_register_saves_updates_and_shows_in_the_portal(self):
        day = date(2026, 10, 13)
        self.assertRedirects(self.take_register(day, "Late"),
                             f"/staff/attendance/?programme={self.programme.slug}&cohort={self.cohort.pk}&date=2026-10-13",
                             fetch_redirect_response=False)
        self.take_register(day, "Absent")  # same day again updates, never duplicates
        self.assertEqual(AttendanceSession.objects.count(), 1)
        self.assertEqual(AttendanceRecord.objects.get().status, "Absent")
        self.take_register(date(2026, 10, 14))
        self.client.force_login(self.user)
        page = self.client.get(self.base + "attendance/")
        self.assertContains(page, "50%")
        self.assertNotContains(page, "No attendance records yet")

    def test_register_refuses_bad_input(self):
        self.take_register(timezone.localdate() + timedelta(days=1))
        self.client.post("/staff/attendance/", {**self.cls, "date": "2026-10-13", f"mark-{self.enrollment.pk}": "Asleep"})
        self.client.post("/staff/attendance/", {**self.cls, "date": "2026-10-13", "mark-999999": "Present"})
        self.assertFalse(AttendanceSession.objects.exists())

    def test_gradebook_draft_then_publish(self):
        m = self.programme.modules.first()
        data = {**self.cls, "module": m.pk, "type": "Project", "assessed_on": "2026-11-01", f"score-{self.enrollment.pk}": "64"}
        self.client.post("/staff/assessments/", {**data, "action": "draft"})
        r = Result.objects.get()
        self.assertEqual((r.status, r.grade), ("Draft", "C"))
        self.assertFalse(Notification.objects.filter(recipient=self.user, type="result").exists())
        self.client.post("/staff/assessments/", {**data, "action": "publish"})
        self.assertEqual(Result.objects.get().status, "Published")
        self.assertTrue(Notification.objects.filter(recipient=self.user, type="result").exists())
        self.client.post("/staff/assessments/", {**data, f"score-{self.enrollment.pk}": "140", "action": "publish"})
        self.assertEqual(Result.objects.get().score, 64)

    def test_certificate_only_when_eligible(self):
        self.client.post("/staff/certificates/", {**self.cls, "action": "issue", "enrollment": self.enrollment.pk})
        self.assertFalse(Certificate.objects.exists())
        self.make_eligible()
        self.assertContains(self.client.get("/staff/certificates/"), "Eligible")
        self.client.post("/staff/certificates/", {**self.cls, "action": "issue", "enrollment": self.enrollment.pk})
        cert = Certificate.objects.get()
        self.assertRegex(cert.number, r"^TSCE/CERT/\d{4}/00001$")
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.status, "Completed")
        self.assertTrue(Notification.objects.filter(recipient=self.user, type="certificate").exists())
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.base + "certificate/"), self.base + "certificate/print/")

    def test_printed_certificate_has_a_qr_code_to_its_verification_page(self):
        self.make_eligible()
        self.client.post("/staff/certificates/", {**self.cls, "action": "issue", "enrollment": self.enrollment.pk})
        cert = Certificate.objects.get()
        url = f"https://tsce.example/pages/verify.html?no={quote(cert.number, safe='')}"
        page = self.client.get(f"/staff/certificates/print/{cert.number}/")
        self.assertContains(page, "<svg")
        self.assertContains(page, "Aisha Garba")
        self.assertContains(page, "NBTE CERTIFIED")
        self.assertNotContains(page, "Verify at")  # only the QR code, no printed link
        self.assertNotContains(page, "Sokoto Road")  # no address
        self.assertContains(self.client.get("/staff/certificates/"), f"/staff/certificates/print/{cert.number}/")
        # the student opens their own copy; other people can't, and students can't use the staff address
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.base + "certificate/print/"), cert.number)
        self.assertEqual(self.client.get(f"/staff/certificates/print/{cert.number}/")["Location"], "/my-applications/")
        self.client.force_login(self.account("x@example.com", name="X"))
        self.assertEqual(self.client.get(self.base + "certificate/print/").status_code, 404)
        # the QR code's target
        from apps.academics.services import verify_url
        self.assertEqual(verify_url(cert.number), url)
        self.client.logout()
        verify = self.client.get(url.replace("https://tsce.example", ""))
        self.assertContains(verify, "Certificate verified")
        self.assertContains(verify, "Aisha Garba")

    def test_revoke_and_reinstate(self):
        self.make_eligible()
        self.client.post("/staff/certificates/", {**self.cls, "action": "issue", "enrollment": self.enrollment.pk})
        cert = Certificate.objects.get()
        self.client.post("/staff/certificates/", {**self.cls, "action": "revoke", "certificate": cert.pk, "reason": ""})
        self.assertEqual(Certificate.objects.get().status, "Issued")  # a reason is required
        self.client.post("/staff/certificates/", {**self.cls, "action": "revoke", "certificate": cert.pk, "reason": "Issued in error"})
        self.assertEqual(Certificate.objects.get().status, "Revoked")
        self.client.logout()
        self.assertContains(self.client.get(f"/pages/verify.html?no={quote(cert.number)}"), "revoked")
        self.client.force_login(self.staff)
        self.client.post("/staff/certificates/", {**self.cls, "action": "issue", "enrollment": self.enrollment.pk})
        again = Certificate.objects.get()
        self.assertEqual((again.status, again.number), ("Issued", cert.number))


class ChangeProgrammeTests(StudentPortalTestCase):
    def run_cmd(self, *args):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("change_programme", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_moves_application_and_enrolment_without_touching_money(self):
        from django.core.management.base import CommandError

        app = self.enrollment.application
        self.assertIn("would move", self.run_cmd("it-essentials", app.number, "--dry-run"))
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.programme.slug, "fullstack")
        self.run_cmd("it-essentials", app.number)
        self.enrollment.refresh_from_db()
        app.refresh_from_db()
        self.assertEqual((app.programme.slug, self.enrollment.programme.slug), ("it-essentials", "it-essentials"))
        self.assertEqual((app.amount_paid, app.payment_status), (55000, "Paid"))
        self.assertTrue(app.events.filter(text__startswith="Moved from").exists())
        with self.assertRaises(CommandError):  # unknown numbers stop the whole run
            self.run_cmd("it-essentials", "TSCE/APP/2026/09999")
