import calendar
from datetime import datetime, timedelta
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


RECURRENCE_CHOICES = [
    ("none", "Keine Wiederholung"),
    ("daily", "Täglich"),
    ("weekly", "Wöchentlich"),
    ("monthly", "Monatlich"),
    ("yearly", "Jährlich"),
    ("custom", "Freie Einzeltermine"),
]

WEEKDAY_CHOICES = [
    ("0", "Mo"), ("1", "Di"), ("2", "Mi"), ("3", "Do"),
    ("4", "Fr"), ("5", "Sa"), ("6", "So"),
]

HONORARIUM_MODE_CHOICES = [
    ("flat", "Pauschal gesamt"),
    ("per_session", "Pro Termin / Einheit"),
    ("per_hour", "Pro Stunde"),
    ("per_participant", "Pro Teilnehmer"),
]


class CalendarCategory(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cal_kit_categories",
    )
    name = models.CharField(max_length=80)
    color_state = models.PositiveSmallIntegerField(default=1)
    icon = models.CharField(max_length=40, blank=True, default="")
    is_default = models.BooleanField(default=False)
    is_shared = models.BooleanField(default=False)
    is_public_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Program(models.Model):
    CARD_MODE_CHOICES = [
        ("equal_max", "Einheitlich groß (Standard)"),
        ("compact_uniform", "Kompakt mit „Mehr lesen“"),
        ("auto", "Automatisch (Inhaltshöhe)"),
    ]
    STATUS_CHOICES = [
        ("draft", "Entwurf (intern)"),
        ("preview", "Vorschau (öffentlich)"),
        ("published", "Freigegeben"),
        ("archived", "Archiviert"),
    ]
    title = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, unique=True, blank=True)
    description = models.TextField(blank=True, default="")
    card_mode = models.CharField(max_length=24, choices=CARD_MODE_CHOICES, default="equal_max")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="published", db_index=True)
    show_in_nav = models.BooleanField(default=True)
    is_public = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False)
    budget_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    position = models.PositiveIntegerField(default=0, db_index=True)
    recap_entry_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "title", "id"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or "programm"
            cand = base
            idx = 2
            while Program.objects.filter(slug=cand).exclude(pk=self.pk).exists():
                cand = f"{base}-{idx}"
                idx += 1
            self.slug = cand
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title


class OfferingTemplate(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cal_kit_offerings",
    )
    program = models.ForeignKey(
        Program,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="offerings",
    )
    category = models.ForeignKey(
        CalendarCategory,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="offerings",
    )
    title = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, blank=True)
    image = models.FileField(upload_to="cal_kit/offerings/%Y/%m/", blank=True, null=True)
    image_url = models.URLField(blank=True, default="")
    media_asset = models.ForeignKey(
        "design_studio.MediaAsset",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    description = models.TextField(blank=True, default="")
    bring_along_note = models.TextField(blank=True, default="")
    material_note = models.CharField(max_length=200, blank=True, default="")
    default_location = models.CharField(max_length=140, blank=True, default="")
    default_duration_minutes = models.PositiveIntegerField(default=120)
    min_participants = models.PositiveIntegerField(null=True, blank=True)
    max_participants = models.PositiveIntegerField(null=True, blank=True)
    instructor_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    instructor_name = models.CharField(max_length=140, blank=True, default="")
    responsible_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    responsible_name = models.CharField(max_length=140, blank=True, default="")
    contract_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    fee_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    fee_non_member = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    fee_reduced = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    honorarium_mode = models.CharField(max_length=20, choices=HONORARIUM_MODE_CHOICES, default="flat")
    honorarium_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    estimated_extra_costs = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    APPROVAL_STATUS_CHOICES = [
        ("draft", "Entwurf"),
        ("pending", "Wartet auf Freigabe"),
        ("approved", "Freigegeben"),
    ]

    position = models.PositiveIntegerField(default=0, db_index=True)
    show_in_program = models.BooleanField(default=True)
    approval_status = models.CharField(max_length=16, choices=APPROVAL_STATUS_CHOICES, default="approved", db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    recap_entry_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "title", "id"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or "angebot"
            cand = base
            idx = 2
            while OfferingTemplate.objects.filter(slug=cand).exclude(pk=self.pk).exists():
                cand = f"{base}-{idx}"
                idx += 1
            self.slug = cand
        super().save(*args, **kwargs)

    @property
    def resolved_image_url(self) -> str:
        if self.media_asset_id:
            try:
                if self.media_asset and self.media_asset.url:
                    return self.media_asset.url
            except Exception:
                pass
        if self.image:
            try:
                return self.image.url
            except Exception:
                pass
        return self.image_url or ""

    def __str__(self):
        return self.title


class CalendarEvent(models.Model):
    uid = models.CharField(max_length=128, unique=True, default=uuid.uuid4)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cal_kit_events",
    )
    category = models.ForeignKey(
        CalendarCategory,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    offering_template = models.ForeignKey(
        OfferingTemplate,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    title = models.CharField(max_length=140)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField()
    all_day = models.BooleanField(default=False)
    location = models.CharField(max_length=140, blank=True, default="")
    resource_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    instructor_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    instructor_name = models.CharField(max_length=140, blank=True, default="")
    responsible_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    responsible_name = models.CharField(max_length=140, blank=True, default="")
    contract_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    fee_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    honorarium_mode = models.CharField(max_length=20, choices=[("", "Wie Vorlage")] + HONORARIUM_MODE_CHOICES, blank=True, default="")
    honorarium_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    allow_registration = models.BooleanField(default=False)
    min_participants = models.PositiveIntegerField(null=True, blank=True)
    max_participants = models.PositiveIntegerField(null=True, blank=True)
    description = models.TextField(blank=True, default="")
    image = models.FileField(upload_to="cal_kit/events/%Y/%m/", blank=True, null=True)
    media_asset = models.ForeignKey(
        "design_studio.MediaAsset",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    color_state = models.PositiveSmallIntegerField(default=1)
    icon = models.CharField(max_length=40, blank=True, default="")
    reminder_minutes = models.PositiveIntegerField(null=True, blank=True)
    reminder_sent = models.BooleanField(default=False)
    is_reminder = models.BooleanField(default=False)
    is_public = models.BooleanField(default=False)
    is_featured = models.BooleanField(default=False, db_index=True)
    highlight_label = models.CharField(max_length=32, blank=True, default="")
    recurrence_rule = models.CharField(
        max_length=16,
        choices=RECURRENCE_CHOICES,
        default="none",
        db_index=True,
    )
    recurrence_interval = models.PositiveSmallIntegerField(default=1)
    recurrence_until = models.DateField(null=True, blank=True)
    # Comma-separated weekday numbers 0=Mon…6=Sun, only used when rule=weekly
    recurrence_weekdays = models.CharField(max_length=20, blank=True, default="")
    # List of {"date": "YYYY-MM-DD", "start": "HH:MM", "end": "HH:MM"} when rule=custom
    custom_dates_json = models.JSONField(default=list, blank=True)
    recap_entry_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_at"]
        indexes = [
            models.Index(fields=["start_at"], name="cal_event_start_at_idx"),
        ]

    def __str__(self):
        return f"{self.title} ({self.start_at:%Y-%m-%d})"

    @property
    def resolved_image_url(self) -> str:
        if self.media_asset_id:
            try:
                if self.media_asset and self.media_asset.url:
                    return self.media_asset.url
            except Exception:
                pass
        if self.image:
            try:
                return self.image.url
            except Exception:
                pass
        if self.offering_template_id and self.offering_template:
            return self.offering_template.resolved_image_url
        return ""

    @property
    def is_recurring(self) -> bool:
        return self.recurrence_rule not in ("", "none")

    def _weekday_set(self) -> set[int]:
        """Return set of active weekday integers (0=Mon) from recurrence_weekdays."""
        if not self.recurrence_weekdays:
            return set()
        result = set()
        for part in self.recurrence_weekdays.split(","):
            part = part.strip()
            if part.isdigit():
                result.add(int(part))
        return result

    def get_occurrences(self, window_start, window_end, max_count=730):
        duration = self.end_at - self.start_at
        # Load exceptions once
        try:
            exc_map = {
                e.original_start: e
                for e in self.exceptions.all()
            }
        except Exception:
            exc_map = {}

        if not self.is_recurring:
            if self.end_at >= window_start and self.start_at <= window_end:
                exc = exc_map.get(self.start_at)
                if exc and exc.cancelled:
                    return
                if exc and (exc.new_start or exc.new_end):
                    yield (exc.new_start or self.start_at, exc.new_end or self.end_at, exc.new_title or self.title)
                else:
                    yield (self.start_at, self.end_at, self.title)
            return

        if self.recurrence_rule == "custom":
            tz = self.start_at.tzinfo
            default_st = self.start_at.timetz() if tz else self.start_at.time()
            raw_list = self.custom_dates_json if isinstance(self.custom_dates_json, list) else []
            for item in raw_list:
                if not isinstance(item, dict) or not item.get("date"):
                    continue
                try:
                    d_obj = datetime.strptime(str(item["date"])[:10], "%Y-%m-%d").date()
                    st_str = str(item.get("start") or "").strip()
                    en_str = str(item.get("end") or "").strip()
                    if st_str and ":" in st_str:
                        hh, mm = [int(x) for x in st_str.split(":", 1)]
                        dt_s = datetime.combine(d_obj, datetime.min.time()).replace(hour=hh, minute=mm)
                    else:
                        dt_s = datetime.combine(d_obj, default_st.replace(tzinfo=None))
                    if tz:
                        dt_s = dt_s.replace(tzinfo=tz)
                    if en_str and ":" in en_str:
                        eh, em = [int(x) for x in en_str.split(":", 1)]
                        dt_e = datetime.combine(d_obj, datetime.min.time()).replace(hour=eh, minute=em)
                        if tz:
                            dt_e = dt_e.replace(tzinfo=tz)
                        if dt_e <= dt_s:
                            dt_e = dt_s + duration
                    else:
                        dt_e = dt_s + duration
                except Exception:
                    continue
                if dt_e >= window_start and dt_s <= window_end:
                    exc = exc_map.get(dt_s)
                    if exc and exc.cancelled:
                        continue
                    if exc and (exc.new_start or exc.new_end):
                        yield (exc.new_start or dt_s, exc.new_end or dt_e, exc.new_title or self.title)
                    else:
                        yield (dt_s, dt_e, self.title)
            return

        until_dt = None
        if self.recurrence_until:
            until_dt = datetime.combine(self.recurrence_until, datetime.max.time())
            if self.start_at.tzinfo:
                until_dt = until_dt.replace(tzinfo=self.start_at.tzinfo)

        interval = max(1, self.recurrence_interval or 1)
        weekdays = self._weekday_set()
        curr = self.start_at
        count = 0

        while count < max_count:
            if until_dt and curr > until_dt:
                break
            if curr > window_end:
                break

            # BYDAY filter + interval for weekly recurrence
            if self.recurrence_rule == "weekly" and weekdays:
                curr_local = timezone.localtime(curr)
                start_local = timezone.localtime(self.start_at)
                start_monday = start_local.date() - timedelta(days=start_local.weekday())
                weeks_diff = (curr_local.date() - start_monday).days // 7
                if curr_local.weekday() not in weekdays or (interval > 1 and weeks_diff % interval != 0):
                    curr = curr + timedelta(days=1)
                    continue

            curr_end = curr + duration
            if curr_end >= window_start and curr <= window_end:
                exc = exc_map.get(curr)
                if not (exc and exc.cancelled):
                    if exc and (exc.new_start or exc.new_end):
                        yield (exc.new_start or curr, exc.new_end or curr_end, exc.new_title or self.title)
                    else:
                        yield (curr, curr_end, self.title)

            # Advance
            if self.recurrence_rule == "daily":
                curr = curr + timedelta(days=interval)
            elif self.recurrence_rule == "weekly":
                if weekdays:
                    curr = curr + timedelta(days=1)
                else:
                    curr = curr + timedelta(weeks=interval)
            elif self.recurrence_rule == "monthly":
                new_year = curr.year + (curr.month - 1 + interval) // 12
                new_month = (curr.month - 1 + interval) % 12 + 1
                max_day = calendar.monthrange(new_year, new_month)[1]
                new_day = min(self.start_at.day, max_day)
                curr = curr.replace(year=new_year, month=new_month, day=new_day)
            elif self.recurrence_rule == "yearly":
                new_year = curr.year + interval
                max_day = calendar.monthrange(new_year, self.start_at.month)[1]
                new_day = min(self.start_at.day, max_day)
                curr = curr.replace(year=new_year, day=new_day)
            else:
                break
            count += 1


class CalendarEventException(models.Model):
    """Override or cancel a single occurrence of a recurring event."""
    event = models.ForeignKey(
        CalendarEvent,
        on_delete=models.CASCADE,
        related_name="exceptions",
    )
    original_start = models.DateTimeField(db_index=True)
    cancelled = models.BooleanField(default=False)
    new_start = models.DateTimeField(null=True, blank=True)
    new_end = models.DateTimeField(null=True, blank=True)
    new_title = models.CharField(max_length=140, blank=True, default="")

    class Meta:
        unique_together = [("event", "original_start")]

    def __str__(self):
        status = "abgesagt" if self.cancelled else "verschoben"
        return f"{self.event.title} @ {self.original_start:%Y-%m-%d %H:%M} ({status})"
