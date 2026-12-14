"""
Move enrolled students to another programme (same intake), e.g. applicants who
weren't eligible for the programme they chose and were placed on IT Essentials.

    python manage.py change_programme it-essentials TSCE/APP/2026/00005 TSCE/APP/2026/00006 --dry-run
    python manage.py change_programme it-essentials TSCE/APP/2026/00005 TSCE/APP/2026/00006

Changes the programme on the application and the enrolment, and logs it on the
application's timeline. Money is not touched: what was paid stays as paid, with
no refund or extra charge. Refuses any student who already has attendance,
results or a certificate, or a class schedule the new programme doesn't offer.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.admissions.models import Application, ApplicationEvent
from apps.programmes.models import Programme


class Command(BaseCommand):
    help = "Move students (by application number) to another programme."

    def add_arguments(self, parser):
        parser.add_argument("programme", help="Programme slug to move them to, e.g. it-essentials")
        parser.add_argument("numbers", nargs="+", help="Application numbers")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, programme, numbers, dry_run=False, **options):
        target = Programme.objects.filter(slug=programme).first()
        if target is None:
            raise CommandError(f"No programme '{programme}'.")
        problems, moves = [], []
        for number in numbers:
            app = Application.objects.select_related("programme", "enrollment").filter(number=number).first()
            e = getattr(app, "enrollment", None) if app else None
            if app is None:
                problems.append(f"{number}: not found")
            elif app.programme_id == target.pk:
                self.stdout.write(f"{number}  {app.full_name}: already on {target.name}, skipped")
            elif e is None:
                problems.append(f"{number} {app.full_name}: not enrolled ({app.status}, {app.payment_status})")
            elif e.attendance.exists() or e.results.exists() or hasattr(e, "certificate"):
                problems.append(f"{number} {app.full_name}: already has attendance, results or a certificate")
            elif app.schedule not in target.schedules:
                problems.append(f"{number} {app.full_name}: schedule '{app.schedule}' isn't offered on {target.name}")
            else:
                moves.append(app)
        for p in problems:
            self.stderr.write(f"!! {p}")
        if problems:
            raise CommandError("Nothing was changed. Fix or remove the numbers above and run again.")
        for app in moves:
            self.stdout.write(f"{app.number}  {app.full_name}: {app.programme.name} → {target.name}")
        if dry_run or not moves:
            self.stdout.write(f"Dry run — {len(moves)} would move." if dry_run else "Nothing to move.")
            return
        with transaction.atomic():
            for app in moves:
                old = app.programme.name
                app.programme = target
                app.save(update_fields=["programme", "updated_at"])
                app.enrollment.programme = target
                app.enrollment.save(update_fields=["programme", "updated_at"])
                ApplicationEvent.objects.create(application=app, text=f"Moved from {old} to {target.name}")
        self.stdout.write(self.style.SUCCESS(f"Moved {len(moves)} student(s) to {target.name}."))
