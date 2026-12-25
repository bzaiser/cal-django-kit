import csv
from datetime import datetime, timedelta
import json
import logging
import os
import re

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from .ical import events_to_ics
from .models import HONORARIUM_MODE_CHOICES, RECURRENCE_CHOICES, CalendarCategory, CalendarEvent, CalendarEventException, OfferingTemplate, Program
from .services import (
    get_cal_profile_labels,
    get_contract_options,
    get_event_billing_summary,
    get_program_billing_summary,
    parse_decimal_or_none,
    resolve_person_name,
)

logger = logging.getLogger(__name__)


def _get_domain_location_options() -> list[dict]:
    """Return structured location options from domain_kit Addresses and Resource AssetItems."""
    if not apps.is_installed("domain_kit"):
        return []
    options = []
    try:
        AssetItem = apps.get_model("domain_kit", "AssetItem")
        for r in AssetItem.objects.filter(asset_type="resource").select_related("address").order_by("title"):
            loc_str = r.title
            if r.address:
                loc_str = f"{r.title} ({r.address.city})" if r.address.city else r.title
            options.append({
                "ref": f"asset:{r.pk}",
                "kind": "resource",
                "group": "Räume & Ressourcen",
                "label": loc_str[:140],
            })
    except Exception:
        pass
    try:
        Address = apps.get_model("domain_kit", "Address")
        addr_qs = (
            Address.objects.select_related("category")
            .filter(
                Q(person__isnull=True)
                | Q(category__purpose="location")
                | Q(category__name__icontains="standort")
                | Q(category__name__icontains="veranstaltung")
                | Q(category__name__icontains="verein")
            )
            .exclude(Q(person__isnull=False) & Q(category__name__icontains="privat"))
            .distinct()
            .order_by("label", "city", "street")
        )
        for a in addr_qs:
            addr_parts = [p for p in [a.street, f"{a.postal_code} {a.city}".strip()] if p]
            addr_txt = ", ".join(addr_parts)
            lbl = f"{a.label}: {addr_txt}" if a.label and addr_txt else (addr_txt or a.label)
            if lbl:
                options.append({
                    "ref": f"addr:{a.pk}",
                    "kind": "address",
                    "group": "Adressen & Standorte",
                    "label": lbl[:140],
                })
    except Exception:
        pass
    return options


def _find_location_conflicts(start_dt, end_dt, location: str = "", resource_ref: str = "", exclude_pk=None) -> list[dict]:
    """Detect overlapping events at the same resource_ref or location across all users."""
    loc = (location or "").strip()
    ref = (resource_ref or "").strip()
    if not ref and not loc:
        return []
    if not start_dt or not end_dt:
        return []

    loc_filter = Q()
    if ref:
        loc_filter |= Q(resource_ref=ref)
    if loc:
        loc_filter |= Q(location__iexact=loc)

    qs = CalendarEvent.objects.filter(loc_filter).select_related("user")
    if exclude_pk and str(exclude_pk).isdigit():
        qs = qs.exclude(pk=int(exclude_pk))

    conflicts = []
    non_rec = qs.filter(recurrence_rule="none", start_at__lt=end_dt, end_at__gt=start_dt)
    for ev in non_rec[:10]:
        s_local = timezone.localtime(ev.start_at) if timezone.is_aware(ev.start_at) else ev.start_at
        e_local = timezone.localtime(ev.end_at) if timezone.is_aware(ev.end_at) else ev.end_at
        conflicts.append({
            "id": ev.id,
            "title": ev.title,
            "location": ev.location,
            "start": s_local.strftime("%d.%m.%Y %H:%M"),
            "end": e_local.strftime("%H:%M"),
            "owner": ev.user.get_username(),
        })

    win_s = start_dt - timedelta(days=1)
    win_e = end_dt + timedelta(days=1)
    rec = qs.exclude(recurrence_rule="none").filter(start_at__lte=win_e).prefetch_related("exceptions")
    for ev in rec[:30]:
        for occ_s, occ_e, occ_t in ev.get_occurrences(win_s, win_e):
            if occ_s < end_dt and occ_e > start_dt:
                s_local = timezone.localtime(occ_s) if timezone.is_aware(occ_s) else occ_s
                e_local = timezone.localtime(occ_e) if timezone.is_aware(occ_e) else occ_e
                conflicts.append({
                    "id": ev.id,
                    "title": occ_t,
                    "location": ev.location,
                    "start": s_local.strftime("%d.%m.%Y %H:%M"),
                    "end": e_local.strftime("%H:%M"),
                    "owner": ev.user.get_username(),
                })
                break
    return conflicts[:10]


def _parse_dt(raw: str, fallback=None):
    if not raw:
        return fallback
    val = raw.strip().replace("Z", "+00:00")
    # Unencoded '+' in URL query strings (e.g. +01:00) is decoded as space by Django
    val = re.sub(r" (\d{2}:\d{2})$", r"+\1", val)
    if len(val) == 10:
        val += "T00:00:00"
    try:
        dt = datetime.fromisoformat(val)
    except (ValueError, TypeError):
        return fallback
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


@login_required
def calendar_view(request):
    from .reminders import dispatch_due_cal_reminders
    try:
        dispatch_due_cal_reminders(user=request.user)
    except Exception:
        pass
    now = timezone.now()
    upcoming_reminders = (
        CalendarEvent.objects.filter(user=request.user, end_at__gte=now)
        .filter(Q(is_reminder=True) | Q(reminder_minutes__isnull=False))
        .order_by("start_at")[:6]
    )
    categories = CalendarCategory.objects.filter(Q(user=request.user) | Q(is_shared=True)).distinct()
    location_options = _get_domain_location_options()
    instructors = _get_domain_instructors()
    own_ref, own_name = _resolve_own_instructor(request.user)
    return render(request, "cal_kit/calendar.html", {
        "upcoming_reminders": upcoming_reminders,
        "categories": categories,
        "location_options": location_options,
        "instructors": instructors,
        "offering_templates": OfferingTemplate.objects.filter(is_active=True).order_by("position", "title", "id") if _programs_enabled() else [],
        "can_write_calendar": _can_write_calendar(request.user),
        "can_shared_edit": _has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False),
        "can_approve_program": _can_approve_program(request.user),
        "own_instructor_ref": own_ref,
        "own_instructor_name": own_name,
        "can_access_offerings": _can_access_offerings(request.user),
        "can_access_billing": _can_access_billing(request.user),
        "cal_programs_enabled": _programs_enabled(),
        "cal_labels": get_cal_profile_labels(),
        "cal_active_tab": "calendar",
    })


@login_required
def conflict_check_view(request):
    start_dt = _parse_dt(request.GET.get("start", ""))
    end_dt = _parse_dt(request.GET.get("end", ""))
    if start_dt and not end_dt:
        end_dt = start_dt + timedelta(hours=1)
    location = (request.GET.get("location") or "").strip()
    resource_ref = (request.GET.get("resource_ref") or "").strip()
    exclude_pk = (request.GET.get("exclude_pk") or "").strip()
    if "_" in exclude_pk:
        exclude_pk = exclude_pk.split("_")[0]
    conflicts = _find_location_conflicts(start_dt, end_dt, location=location, resource_ref=resource_ref, exclude_pk=exclude_pk)
    return JsonResponse({"conflicts": conflicts})


@login_required
def events_json_view(request):
    from .reminders import dispatch_due_cal_reminders
    try:
        dispatch_due_cal_reminders(user=request.user)
    except Exception:
        pass
    start_raw = request.GET.get("start")
    end_raw = request.GET.get("end")
    window_start = _parse_dt(start_raw, fallback=timezone.now() - timedelta(days=60))
    window_end = _parse_dt(end_raw, fallback=timezone.now() + timedelta(days=90))

    # Optional multi-calendar filter: comma-separated category IDs and/or "personal"
    cat_raw = (request.GET.get("category") or "").strip()
    cat_filter = None
    if cat_raw:
        parts = [p.strip() for p in cat_raw.split(",") if p.strip()]
        cat_ids = [int(p) for p in parts if p.isdigit()]
        include_personal = "personal" in parts
        cat_q = Q()
        if cat_ids:
            cat_q |= Q(category_id__in=cat_ids)
        if include_personal:
            cat_q |= Q(category__isnull=True)
        if cat_q:
            cat_filter = cat_q
        elif parts:
            cat_filter = Q(pk__in=[])

    visible_filter = Q(user=request.user) | Q(category__is_shared=True)
    non_recurring = CalendarEvent.objects.filter(
        visible_filter,
        recurrence_rule="none",
        end_at__gte=window_start,
        start_at__lte=window_end,
    ).select_related("category", "offering_template", "media_asset").distinct()
    recurring = CalendarEvent.objects.filter(
        visible_filter,
        start_at__lte=window_end,
    ).exclude(recurrence_rule="none").prefetch_related("exceptions").select_related("category", "offering_template", "media_asset").distinct()

    if cat_filter is not None:
        non_recurring = non_recurring.filter(cat_filter)
        recurring = recurring.filter(cat_filter)

    items = []
    is_shared_editor = _has_shared_editor_access(request.user)
    user_inst_refs = _user_instructor_refs(request.user)

    def _event_summary_text(ev) -> str:
        if ev.recurrence_rule == "custom" and isinstance(ev.custom_dates_json, list) and len(ev.custom_dates_json) > 1:
            day_parts = []
            for cd in ev.custom_dates_json:
                if isinstance(cd, dict) and cd.get("date"):
                    try:
                        day_parts.append(datetime.strptime(str(cd["date"])[:10], "%Y-%m-%d").date().strftime("%d.%m."))
                    except ValueError:
                        pass
            if len(day_parts) > 1:
                preview = " · ".join(day_parts[:4]) + (" …" if len(day_parts) > 4 else "")
                return f"{len(day_parts)} Kurstage: {preview}"
        if ev.recurrence_rule == "daily" and ev.recurrence_until:
            s_d = timezone.localtime(ev.start_at).date()
            days_cnt = (ev.recurrence_until - s_d).days + 1
            if days_cnt >= 2:
                return f"{days_cnt} Tage: {s_d:%d.%m.} – {ev.recurrence_until:%d.%m.%Y}"
        if ev.recurrence_rule in ("weekly", "monthly") and ev.recurrence_until:
            s_d = timezone.localtime(ev.start_at).date()
            return f"Serie: {s_d:%d.%m.} – {ev.recurrence_until:%d.%m.%Y}"
        return ""

    def _add_event(ev, occ_start, occ_end, occ_title, occ_id):
        color = f"var(--theme-state-{ev.color_state}, var(--app-primary, #0d6efd))"
        items.append({
            "id": str(occ_id),
            "title": occ_title,
            "start": timezone.localtime(occ_start).isoformat() if timezone.is_aware(occ_start) else occ_start.isoformat(),
            "end": timezone.localtime(occ_end).isoformat() if timezone.is_aware(occ_end) else occ_end.isoformat(),
            "allDay": ev.all_day,
            "backgroundColor": color,
            "borderColor": color,
            "extendedProps": {
                "master_id": str(ev.id),
                "location": ev.location,
                "resource_ref": ev.resource_ref,
                "instructor_ref": ev.instructor_ref,
                "instructor_name": ev.instructor_name,
                "allow_registration": ev.allow_registration,
                "max_participants": ev.max_participants,
                "registration_count": _event_registration_count(ev.id) if ev.allow_registration else 0,
                "description": ev.description,
                "color_state": ev.color_state,
                "icon": ev.icon,
                "reminder_minutes": ev.reminder_minutes,
                "is_reminder": ev.is_reminder,
                "is_public": ev.is_public,
                "is_featured": ev.is_featured,
                "highlight_label": ev.highlight_label,
                "all_day": ev.all_day,
                "has_alarm": ev.reminder_minutes is not None,
                "has_location": bool(ev.location),
                "is_recurring": ev.is_recurring,
                "recurrence_rule": ev.recurrence_rule,
                "recurrence_interval": ev.recurrence_interval,
                "recurrence_until": ev.recurrence_until.isoformat() if ev.recurrence_until else "",
                "recurrence_weekdays": ev.recurrence_weekdays,
                "master_start": timezone.localtime(ev.start_at).isoformat() if timezone.is_aware(ev.start_at) else ev.start_at.isoformat(),
                "master_end": timezone.localtime(ev.end_at).isoformat() if timezone.is_aware(ev.end_at) else ev.end_at.isoformat(),
                "custom_dates": ev.custom_dates_json if (ev.recurrence_rule == "custom" and isinstance(ev.custom_dates_json, list)) else [],
                "category_id": ev.category_id,
                "category_name": ev.category.name if ev.category else "",
                "offering_template_id": ev.offering_template_id,
                "offering_template_title": ev.offering_template.title if ev.offering_template else "",
                "course_summary": _event_summary_text(ev),
                "image_url": ev.resolved_image_url,
                "media_asset_id": str(ev.media_asset_id) if ev.media_asset_id else "",
                "media_asset_title": ev.media_asset.title if ev.media_asset else "",
                "media_asset_thumb": ev.media_asset.thumb_url if ev.media_asset else "",
                "has_own_image": bool(ev.image or ev.media_asset_id),
                "read_only": (
                    ev.user_id != request.user.id
                    and not is_shared_editor
                    and ev.instructor_ref not in user_inst_refs
                ),
            },
        })

    for ev in non_recurring:
        _add_event(ev, ev.start_at, ev.end_at, ev.title, ev.id)

    for ev in recurring:
        for occ_start, occ_end, occ_title in ev.get_occurrences(window_start, window_end):
            occ_id = f"{ev.id}_{timezone.localtime(occ_start).strftime('%Y%m%d%H%M')}"
            _add_event(ev, occ_start, occ_end, occ_title, occ_id)

    # Invoke configured external event providers (e.g. Buckezz list items) when no specific category filter is active
    if not cat_raw:
        providers = getattr(settings, "CAL_KIT_EVENT_PROVIDERS", [])
        for prov in providers:
            try:
                if isinstance(prov, str):
                    import importlib
                    mod_name, func_name = prov.rsplit(".", 1)
                    prov_fn = getattr(importlib.import_module(mod_name), func_name)
                else:
                    prov_fn = prov
                extra = prov_fn(request, window_start, window_end)
                if extra:
                    items.extend(extra)
            except Exception:
                logger.exception("CAL_KIT_EVENT_PROVIDERS error in %r", prov)

    return JsonResponse(items, safe=False)


def _get_domain_instructors():
    if not apps.is_installed("domain_kit"):
        return {"lead": [], "other": []}
    try:
        from domain_kit.models import Person

        lead_keywords = ("dozent", "referent", "kursleiter", "trainer", "vorstand", "leitung")
        lead = []
        other = []
        qs = Person.objects.select_related("category").prefetch_related("roles").order_by("last_name", "first_name")[:300]
        for p in qs:
            role_names = [r.name for r in p.roles.all()]
            meta = []
            if role_names:
                meta.append(", ".join(role_names))
            elif p.category:
                meta.append(p.category.name)
            if p.email:
                meta.append(p.email)
            elif p.company:
                meta.append(p.company)
            label = f"{p.full_name} – {' · '.join(meta)}" if meta else p.full_name
            entry = {"ref": f"person:{p.id}", "name": p.full_name, "label": label}
            is_lead = any(any(kw in rn.lower() for kw in lead_keywords) for rn in role_names) or bool(p.is_public)
            if is_lead:
                lead.append(entry)
            else:
                other.append(entry)
        return {"lead": lead, "other": other}
    except Exception:
        return {"lead": [], "other": []}


def _user_instructor_refs(user) -> set[str]:
    if not user or not getattr(user, "is_authenticated", False) or not apps.is_installed("domain_kit"):
        return set()
    try:
        from domain_kit.models import Person
        return {f"person:{pid}" for pid in Person.objects.filter(user=user).values_list("id", flat=True)}
    except Exception:
        return set()


def _resolve_own_instructor(user) -> tuple[str, str]:
    if not user or not getattr(user, "is_authenticated", False):
        return ("", "")
    if apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import Person
            p = Person.objects.filter(user=user).first()
            if p:
                return (f"person:{p.id}", p.full_name)
        except Exception:
            pass
    return ("", (user.get_full_name() or user.username or "").strip()[:140])


def _programs_enabled() -> bool:
    try:
        from design_studio.features import feature_enabled
        return bool(feature_enabled("programs"))
    except Exception:
        return bool(getattr(settings, "CAL_KIT_ENABLE_PROGRAMS", True))


def _can_approve_program(user) -> bool:
    if not _programs_enabled():
        return False
    from design_studio.permissions import user_has_role
    return user_has_role(user, "program_approve", allow_when_no_groups=True)


def _notify_program_approvers(tpl: OfferingTemplate, actor) -> None:
    if not apps.is_installed("notify_kit"):
        return
    try:
        from django.contrib.auth import get_user_model
        from design_studio.permissions import get_role_group_names
        from notify_kit.services import notify
        User = get_user_model()
        gnames = get_role_group_names("program_approve")
        recipients = User.objects.filter(Q(is_superuser=True) | Q(groups__name__in=gnames)).filter(is_active=True).distinct()
        actor_name = (actor.get_full_name() or actor.username or "Dozent").strip()
        for u in recipients:
            if u.pk == getattr(actor, "pk", None):
                continue
            notify(
                u,
                f"Kursvorlage wartet auf Freigabe: {tpl.title}",
                f"{actor_name} hat die Kursvorlage „{tpl.title}“ eingereicht. Bitte prüfen und freigeben.",
                link="/calendar/offerings/",
                category="calendar",
            )
    except Exception:
        pass


def _event_registration_count(event_id: int) -> int:
    if not apps.is_installed("list_kit"):
        return 0
    try:
        from list_kit.models import Entry
        return (
            Entry.objects.filter(
                collection__template__slug="kurs-anmeldung",
                custom_data_json__event_id=str(event_id),
            )
            .exclude(status__iexact="Abgelehnt")
            .exclude(status__iexact="Abgesagt")
            .exclude(status__iexact="Warteliste")
            .exclude(status__iexact="Waitlist")
            .count()
        )
    except Exception:
        return 0


def _can_write_calendar(user) -> bool:
    from design_studio.permissions import user_has_role
    return user_has_role(user, "calendar_write", allow_when_no_groups=True)


def _can_access_offerings(user) -> bool:
    if not _programs_enabled():
        return False
    from design_studio.permissions import user_has_role
    return user_has_role(user, "calendar_offerings", allow_when_no_groups=True)


def _can_access_billing(user) -> bool:
    if not _programs_enabled():
        return False
    from design_studio.permissions import user_has_role
    return user_has_role(user, "calendar_billing", allow_when_no_groups=True)


def _has_billing_manage_access(user) -> bool:
    from design_studio.permissions import user_has_role
    return _has_shared_editor_access(user) or user_has_role(user, "finance")


def _has_shared_editor_access(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    from design_studio.permissions import get_role_group_names
    return user.groups.filter(name__in=get_role_group_names("calendar_shared")).exists()


@login_required
@require_POST
def save_event_view(request):
    if not _can_write_calendar(request.user):
        return JsonResponse({"status": "error", "message": "Keine Schreibberechtigung im Kalender."}, status=403)
    pk = (request.POST.get("pk") or "").strip()
    if "_" in pk:
        pk = pk.split("_")[0]
    if pk:
        inst_refs = _user_instructor_refs(request.user)
        if _has_shared_editor_access(request.user):
            ev = get_object_or_404(CalendarEvent, Q(pk=pk) & (Q(user=request.user) | Q(category__is_shared=True)))
        elif inst_refs:
            ev = get_object_or_404(CalendarEvent, Q(pk=pk) & (Q(user=request.user) | Q(instructor_ref__in=inst_refs)))
        else:
            ev = get_object_or_404(CalendarEvent, pk=pk, user=request.user)
    else:
        ev = CalendarEvent(user=request.user)
    title = (request.POST.get("title") or "").strip()[:140]
    start_raw = request.POST.get("start_at", "")
    if not title or not start_raw:
        return JsonResponse({"status": "error", "message": "Titel und Start erforderlich."}, status=400)

    start_dt = _parse_dt(start_raw)
    end_dt = _parse_dt(request.POST.get("end_at", ""), fallback=start_dt + timedelta(hours=1))
    if end_dt < start_dt:
        end_dt = start_dt + timedelta(hours=1)

    ev.title = title
    ev.start_at = start_dt
    ev.end_at = end_dt
    ev.all_day = bool(request.POST.get("all_day"))
    if "is_reminder" in request.POST or "form_has_reminder_flag" in request.POST:
        ev.is_reminder = bool(request.POST.get("is_reminder"))
    can_shared = _has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)
    if "is_public" in request.POST or "form_has_public_flag" in request.POST:
        ev.is_public = bool(request.POST.get("is_public")) if _can_approve_program(request.user) else False
    if "form_has_highlight_flag" in request.POST or "is_featured" in request.POST or "highlight_label" in request.POST:
        if _can_approve_program(request.user):
            ev.is_featured = bool(request.POST.get("is_featured"))
            ev.highlight_label = (request.POST.get("highlight_label") or "").strip()[:32]
    if "reminder_minutes" in request.POST:
        raw_rem = (request.POST.get("reminder_minutes") or "").strip()
        if raw_rem.isdigit():
            ev.reminder_minutes = min(10080, int(raw_rem))
        else:
            ev.reminder_minutes = None
        ev.reminder_sent = False
    ev.location = (request.POST.get("location") or "").strip()[:140]
    if "resource_ref" in request.POST:
        ev.resource_ref = (request.POST.get("resource_ref") or "").strip()[:64]
    if not can_shared:
        own_ref, own_name = _resolve_own_instructor(request.user)
        ev.instructor_ref = own_ref
        ev.instructor_name = own_name
    elif "instructor_ref" in request.POST or "form_has_instructor" in request.POST:
        iref = (request.POST.get("instructor_ref") or "").strip()[:64]
        ev.instructor_ref = iref
        iname = (request.POST.get("instructor_name") or "").strip()[:140]
        if iref.startswith("person:") and not iname and apps.is_installed("domain_kit"):
            try:
                from domain_kit.models import Person
                p_obj = Person.objects.filter(pk=int(iref.split(":", 1)[1])).first()
                iname = p_obj.full_name if p_obj else ""
            except Exception:
                pass
        ev.instructor_name = iname
    if "responsible_ref" in request.POST or "responsible_name" in request.POST:
        rref = (request.POST.get("responsible_ref") or "").strip()[:64]
        ev.responsible_ref = rref
        rname = (request.POST.get("responsible_name") or "").strip()[:140]
        if rref.startswith("person:") and not rname:
            rname = resolve_person_name(rref)
        ev.responsible_name = rname
    if "contract_ref" in request.POST:
        ev.contract_ref = (request.POST.get("contract_ref") or "").strip()[:64]
    if "fee_amount" in request.POST:
        ev.fee_amount = parse_decimal_or_none(request.POST.get("fee_amount"))
    if "offering_template_id" in request.POST:
        otid = (request.POST.get("offering_template_id") or "").strip()
        ev.offering_template = OfferingTemplate.objects.filter(pk=int(otid)).first() if otid.isdigit() else None
    if "allow_registration" in request.POST or "form_has_registration" in request.POST:
        ev.allow_registration = bool(request.POST.get("allow_registration"))
    if "max_participants" in request.POST:
        raw_mp = (request.POST.get("max_participants") or "").strip()
        ev.max_participants = int(raw_mp) if raw_mp.isdigit() and int(raw_mp) > 0 else None
    ev.description = (request.POST.get("description") or "").strip()
    if "media_asset_id" in request.POST:
        raw_maid = (request.POST.get("media_asset_id") or "").strip()
        if raw_maid:
            try:
                from design_studio.models import MediaAsset
                ev.media_asset = MediaAsset.objects.filter(pk=raw_maid).first()
            except Exception:
                pass
        else:
            ev.media_asset = None
    if request.POST.get("remove_image") == "1":
        if ev.image:
            ev.image.delete(save=False)
            ev.image = None
        ev.media_asset = None
    if "image" in request.FILES:
        ev.image = request.FILES["image"]
    if "color_state" in request.POST:
        try:
            ev.color_state = max(1, min(8, int(request.POST.get("color_state") or 1)))
        except (TypeError, ValueError):
            ev.color_state = 1
    if "icon" in request.POST:
        raw_icon = (request.POST.get("icon") or "").strip()[:40]
        ev.icon = raw_icon if (raw_icon.startswith("bi-") or raw_icon == "none") else ""

    prev_rule = ev.recurrence_rule if ev.pk else "none"
    prev_start = ev.start_at if ev.pk else None
    if ev.pk:
        try:
            prev_start = CalendarEvent.objects.only("start_at").get(pk=ev.pk).start_at
        except CalendarEvent.DoesNotExist:
            prev_start = None
    if "recurrence_rule" in request.POST:
        rule = (request.POST.get("recurrence_rule") or "").strip()
        if rule in dict(RECURRENCE_CHOICES):
            ev.recurrence_rule = rule
        elif ev.pk and prev_rule and prev_rule != "none":
            # Leeres/unbekanntes Feld darf eine bestehende Serie nie aufloesen.
            ev.recurrence_rule = prev_rule
        else:
            ev.recurrence_rule = "none"
    if "recurrence_interval" in request.POST:
        try:
            ev.recurrence_interval = max(1, min(99, int(request.POST.get("recurrence_interval") or 1)))
        except (TypeError, ValueError):
            ev.recurrence_interval = 1
    if "recurrence_until" in request.POST:
        until_raw = (request.POST.get("recurrence_until") or "").strip()
        if until_raw:
            try:
                ev.recurrence_until = datetime.fromisoformat(until_raw).date()
            except Exception:
                ev.recurrence_until = None
        else:
            ev.recurrence_until = None

    # BYDAY weekdays (comma-sep digits 0-6)
    if "recurrence_weekdays" in request.POST:
        raw_wd = (request.POST.get("recurrence_weekdays") or "").strip()
        valid_wd = [d for d in raw_wd.split(",") if d.strip().isdigit() and 0 <= int(d.strip()) <= 6]
        ev.recurrence_weekdays = ",".join(valid_wd) if ev.recurrence_rule == "weekly" else ""
    elif ev.recurrence_rule != "weekly":
        ev.recurrence_weekdays = ""
    # Vorkommen einer Serie bearbeitet: Datum des Serienstarts behalten, nur Uhrzeit uebernehmen.
    occ_raw = (request.POST.get("occ_id") or "").strip()
    if (
        ev.pk and prev_start and "_" in occ_raw
        and ev.recurrence_rule in ("daily", "weekly", "monthly", "yearly")
        and prev_rule == ev.recurrence_rule
    ):
        try:
            occ_date = datetime.strptime(occ_raw.split("_", 1)[1][:8], "%Y%m%d").date()
        except ValueError:
            occ_date = None
        master_date = timezone.localtime(prev_start).date()
        if occ_date and occ_date != master_date and timezone.localtime(ev.start_at).date() == occ_date:
            duration = ev.end_at - ev.start_at
            loc_s = timezone.localtime(ev.start_at)
            ev.start_at = loc_s.replace(year=master_date.year, month=master_date.month, day=master_date.day)
            ev.end_at = ev.start_at + duration
    if ev.recurrence_rule == "custom":
        has_custom_form = request.POST.get("form_has_custom_dates") == "1" or bool(request.POST.getlist("custom_date"))
        existing = ev.custom_dates_json if isinstance(ev.custom_dates_json, list) else []
        if has_custom_form or not existing or prev_rule != "custom":
            ev.custom_dates_json = _parse_custom_dates_from_post(request, ev.start_at, ev.end_at)
        if ev.custom_dates_json:
            first_d = ev.custom_dates_json[0]
            f_start = _parse_dt(f"{first_d['date']}T{first_d['start']}")
            f_end = _parse_dt(f"{first_d['date']}T{first_d['end']}")
            if f_start:
                ev.start_at = f_start
            if f_end and f_end > ev.start_at:
                ev.end_at = f_end

    # Category
    cat_id = (request.POST.get("category") or "").strip()
    if cat_id and cat_id.isdigit():
        try:
            ev.category = CalendarCategory.objects.filter(Q(pk=cat_id) & (Q(user=request.user) | Q(is_shared=True))).first()
            if ev.category and ev.category.is_public_default and "is_public" not in request.POST and "form_has_public_flag" not in request.POST:
                ev.is_public = True
        except CalendarCategory.DoesNotExist:
            ev.category = None
    else:
        ev.category = None

    ev.save()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from django.urls import reverse
        return JsonResponse({
            "ok": True,
            "status": "ok",
            "id": ev.id,
            "pk": ev.id,
            "edit_url": reverse("cal_kit:event_editor_edit", args=[ev.id]),
            "message": "Termin gespeichert.",
        })
    messages.success(request, _("Termin gespeichert."))
    return redirect("cal_kit:calendar")


@login_required
@require_POST
def move_event_view(request, pk):
    if not _can_write_calendar(request.user):
        return JsonResponse({"status": "error", "message": "Keine Schreibberechtigung im Kalender."}, status=403)
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"status": "error"}, status=400)

    real_pk = str(pk).split("_")[0] if "_" in str(pk) else str(pk)
    if not real_pk.isdigit():
        handlers = getattr(settings, "CAL_KIT_MOVE_HANDLERS", [])
        for handler in handlers:
            try:
                if isinstance(handler, str):
                    import importlib
                    mod_name, func_name = handler.rsplit(".", 1)
                    handler_fn = getattr(importlib.import_module(mod_name), func_name)
                else:
                    handler_fn = handler
                res = handler_fn(request, str(pk), payload)
                if res:
                    return JsonResponse({"status": "ok"})
            except Exception:
                logger.exception("CAL_KIT_MOVE_HANDLERS error in %r", handler)
        return JsonResponse({"status": "error", "message": "Event cannot be moved."}, status=400)

    # Check if this is an occurrence id (has underscore = timestamp suffix)
    is_occurrence = "_" in str(pk)
    ev = get_object_or_404(CalendarEvent, pk=real_pk, user=request.user)

    scope = payload.get("scope", "all")  # "this" or "all"

    new_start = _parse_dt(payload.get("start")) if payload.get("start") else None
    new_end = _parse_dt(payload.get("end")) if payload.get("end") else None
    all_day = payload.get("allDay")

    if ev.is_recurring and is_occurrence and scope == "this":
        # Create/update an exception for this occurrence
        orig_start_str = str(pk).split("_", 1)[1]  # YYYYmmddHHMM
        try:
            orig_start = timezone.make_aware(datetime.strptime(orig_start_str, "%Y%m%d%H%M"))
        except Exception:
            orig_start = ev.start_at
        exc, _ = CalendarEventException.objects.update_or_create(
            event=ev, original_start=orig_start,
            defaults={"new_start": new_start, "new_end": new_end, "cancelled": False}
        )
    else:
        if new_start:
            ev.start_at = new_start
        if new_end:
            ev.end_at = new_end
        elif ev.end_at < ev.start_at:
            ev.end_at = ev.start_at + timedelta(hours=1)
        if all_day is not None:
            ev.all_day = bool(all_day)
        ev.save()

    return JsonResponse({"status": "ok"})


@login_required
@require_POST
def delete_event_view(request, pk):
    if not _can_write_calendar(request.user):
        return JsonResponse({"status": "error", "message": "Keine Schreibberechtigung im Kalender."}, status=403)
    real_pk = pk.split("_")[0] if "_" in str(pk) else pk
    is_occurrence = "_" in str(pk)
    ev = get_object_or_404(CalendarEvent, pk=real_pk)
    if ev.user_id != request.user.id and not (_has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)):
        return JsonResponse({"status": "error", "message": "Keine Löschberechtigung für diesen Termin."}, status=403)

    scope = request.POST.get("scope", "all")  # "this" or "all"

    if ev.is_recurring and is_occurrence and scope == "this":
        # Cancel only this occurrence via exception
        orig_start_str = str(pk).split("_", 1)[1]
        try:
            orig_start = timezone.make_aware(datetime.strptime(orig_start_str, "%Y%m%d%H%M"))
        except Exception:
            orig_start = ev.start_at
        CalendarEventException.objects.update_or_create(
            event=ev, original_start=orig_start,
            defaults={"cancelled": True}
        )
        # Auto-cleanup: if zero active occurrences remain, remove empty parent CalendarEvent
        from .services import _event_active_occurrences_count
        if _event_active_occurrences_count(ev) == 0:
            ev.delete()
    else:
        ev.delete()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"status": "ok"})
    messages.success(request, _("Termin gelöscht."))
    next_url = (request.POST.get("next") or "").strip()
    if next_url and next_url.startswith("/"):
        return redirect(next_url)
    return redirect("cal_kit:calendar")


def ical_feed_view(request):
    user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
    token = (request.GET.get("token") or "").strip()
    if not user and token:
        from django.contrib.auth import get_user_model
        User = get_user_model()
        try:
            from core.models import Person
            p = Person.objects.filter(access_token=token).select_related("user").first()
            if p and p.user:
                user = p.user
        except Exception:
            pass
        if not user:
            try:
                from django.core.signing import TimestampSigner
                signer = TimestampSigner()
                user_id = signer.unsign(token, max_age=365 * 86400)
                user = User.objects.filter(pk=user_id).first()
            except Exception:
                pass

    if not user:
        return HttpResponse("Unauthorized (bitte anmelden oder gültigen Feed-Token angeben)", status=401)

    cal_name = (
        getattr(settings, "CAL_KIT_CALENDAR_NAME", "")
        or getattr(settings, "DESIGN_STUDIO_APP_NAME", "")
        or "Kalender"
    )
    events = CalendarEvent.objects.filter(user=user).prefetch_related("exceptions")
    ics = events_to_ics(events, cal_name=cal_name)

    # Optional: append provider ICS events (e.g. Buckezz list deadlines)
    try:
        from core.calendar_provider import get_buckezz_ical_events
        extra_lines = get_buckezz_ical_events(user)
        if extra_lines:
            idx = ics.rfind("END:VCALENDAR")
            if idx != -1:
                ics = ics[:idx] + extra_lines + "\r\n" + ics[idx:]
    except Exception:
        pass

    from django.utils.text import slugify
    fname = slugify(cal_name) or "calendar"
    resp = HttpResponse(ics, content_type="text/calendar; charset=utf-8")
    resp["Content-Disposition"] = f'inline; filename="{fname}.ics"'
    return resp


# ── Category CRUD ──────────────────────────────────────────────────────────────

@login_required
@require_POST
def save_category_view(request):
    if not _can_write_calendar(request.user):
        return JsonResponse({"status": "error", "message": "Keine Schreibberechtigung."}, status=403)
    pk = (request.POST.get("pk") or "").strip()
    cat = (
        get_object_or_404(CalendarCategory, Q(pk=pk) & (Q(user=request.user) | Q(is_shared=True)))
        if pk
        else CalendarCategory(user=request.user)
    )
    cat.name = (request.POST.get("name") or "").strip()[:80]
    if not cat.name:
        return JsonResponse({"status": "error", "message": "Name erforderlich."}, status=400)
    try:
        cat.color_state = max(1, min(8, int(request.POST.get("color_state") or 1)))
    except (TypeError, ValueError):
        cat.color_state = 1
    raw_icon = (request.POST.get("icon") or "").strip()[:40]
    cat.icon = raw_icon if raw_icon.startswith("bi-") else ""
    cat.is_shared = bool(request.POST.get("is_shared"))
    cat.is_public_default = bool(request.POST.get("is_public_default"))
    cat.save()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"status": "ok", "id": cat.id, "name": cat.name, "color_state": cat.color_state})
    return redirect("cal_kit:calendar")


@login_required
@require_POST
def delete_category_view(request, pk):
    if not _can_write_calendar(request.user):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"status": "error", "message": "Keine Schreibberechtigung."}, status=403)
        return HttpResponse("Keine Schreibberechtigung.", status=403)
    cat = get_object_or_404(CalendarCategory, Q(pk=pk) & (Q(user=request.user) | Q(is_shared=True)))
    cat.delete()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"status": "ok"})
    return redirect("cal_kit:calendar")


# ── Offerings & Billing ────────────────────────────────────────────────────────

@login_required
def offering_list_view(request):
    if not _can_access_offerings(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    cal_labels = get_cal_profile_labels()
    can_manage = _has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)
    can_approve = _can_approve_program(request.user)
    own_ref, own_name = _resolve_own_instructor(request.user)
    if request.method == "POST":
        pk = (request.POST.get("pk") or "").strip()
        if pk:
            tpl = get_object_or_404(OfferingTemplate, pk=pk)
            if tpl.user_id != request.user.id and not can_manage and tpl.instructor_ref not in _user_instructor_refs(request.user):
                return HttpResponse("Kein Zugriff.", status=403)
        else:
            tpl = OfferingTemplate(user=request.user)

        tpl.title = (request.POST.get("title") or "").strip()[:160] or "Angebot"
        cat_id = (request.POST.get("category") or "").strip()
        tpl.category = CalendarCategory.objects.filter(pk=int(cat_id)).first() if cat_id.isdigit() else None
        tpl.description = (request.POST.get("description") or "").strip()
        tpl.bring_along_note = (request.POST.get("bring_along_note") or "").strip()
        tpl.material_note = (request.POST.get("material_note") or "").strip()[:200]
        tpl.default_location = (request.POST.get("default_location") or "").strip()[:140]
        try:
            tpl.default_duration_minutes = max(15, min(1440, int(request.POST.get("default_duration_minutes") or 120)))
        except (TypeError, ValueError):
            tpl.default_duration_minutes = 120
        raw_min = (request.POST.get("min_participants") or "").strip()
        tpl.min_participants = int(raw_min) if raw_min.isdigit() and int(raw_min) > 0 else None
        raw_max = (request.POST.get("max_participants") or "").strip()
        tpl.max_participants = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else None

        if not can_manage:
            tpl.instructor_ref = own_ref
            tpl.instructor_name = own_name
        else:
            iref = (request.POST.get("instructor_ref") or "").strip()[:64]
            tpl.instructor_ref = iref
            tpl.instructor_name = (request.POST.get("instructor_name") or "").strip()[:140] or resolve_person_name(iref)

        rref = (request.POST.get("responsible_ref") or "").strip()[:64]
        tpl.responsible_ref = rref
        tpl.responsible_name = (request.POST.get("responsible_name") or "").strip()[:140] or resolve_person_name(rref)

        tpl.contract_ref = (request.POST.get("contract_ref") or "").strip()[:64]
        tpl.fee_amount = parse_decimal_or_none(request.POST.get("fee_amount"))
        tpl.fee_non_member = parse_decimal_or_none(request.POST.get("fee_non_member"))
        tpl.fee_reduced = parse_decimal_or_none(request.POST.get("fee_reduced"))
        hmode = (request.POST.get("honorarium_mode") or "flat").strip()
        if hmode in dict(HONORARIUM_MODE_CHOICES):
            tpl.honorarium_mode = hmode
        tpl.honorarium_amount = parse_decimal_or_none(request.POST.get("honorarium_amount"))
        if "estimated_extra_costs" in request.POST:
            tpl.estimated_extra_costs = parse_decimal_or_none(request.POST.get("estimated_extra_costs"))
        if tpl.honorarium_amount is None and tpl.contract_ref.startswith("contract:") and apps.is_installed("domain_kit"):
            try:
                from domain_kit.models import AssetItem
                c_obj = AssetItem.objects.filter(pk=int(tpl.contract_ref.split(":", 1)[1])).first()
                if c_obj and c_obj.quantity:
                    tpl.honorarium_amount = c_obj.quantity
            except Exception:
                pass
        if can_approve:
            tpl.show_in_program = bool(request.POST.get("show_in_program"))
            tpl.approval_status = "approved"
        else:
            tpl.show_in_program = False
            tpl.approval_status = "pending"
        if "is_active_present" in request.POST:
            tpl.is_active = bool(request.POST.get("is_active"))
        prog_id = (request.POST.get("program") or "").strip()
        tpl.program = Program.objects.filter(pk=int(prog_id)).first() if prog_id.isdigit() else None
        raw_pos = (request.POST.get("position") or "").strip()
        if raw_pos.isdigit():
            tpl.position = int(raw_pos)
        elif not pk and tpl.position == 0:
            max_pos = OfferingTemplate.objects.order_by("-position").values_list("position", flat=True).first() or 0
            tpl.position = max_pos + 10
        if "media_asset_id" in request.POST:
            raw_maid = (request.POST.get("media_asset_id") or "").strip()
            if raw_maid:
                try:
                    from design_studio.models import MediaAsset
                    tpl.media_asset = MediaAsset.objects.filter(pk=raw_maid).first()
                except Exception:
                    pass
            else:
                tpl.media_asset = None
        if request.FILES.get("image"):
            tpl.image = request.FILES["image"]
        elif request.POST.get("remove_image") == "1":
            tpl.image = None
            tpl.media_asset = None
        if "image_url" in request.POST:
            tpl.image_url = (request.POST.get("image_url") or "").strip()[:200]
        tpl.save()
        if not can_approve:
            _notify_program_approvers(tpl, request.user)
            msg = f"{cal_labels['offering_singular']} „{tpl.title}“ gespeichert – wartet auf Freigabe durch Leitung / Redaktion."
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                from django.urls import reverse
                return JsonResponse({"ok": True, "pk": tpl.id, "edit_url": reverse("cal_kit:offering_editor_edit", args=[tpl.id]), "message": msg})
            messages.info(request, msg)
        else:
            msg = f"{cal_labels['offering_singular']} „{tpl.title}“ gespeichert."
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                from django.urls import reverse
                return JsonResponse({"ok": True, "pk": tpl.id, "edit_url": reverse("cal_kit:offering_editor_edit", args=[tpl.id]), "message": msg})
            messages.success(request, msg)
        return redirect("cal_kit:offering_list")

    from urllib.parse import urlencode

    _FILTER_KEYS = ("status", "program", "category", "sort", "q")
    if request.GET.get("reset") == "1":
        request.session.pop("cal_offerings_filters", None)
        return redirect("cal_kit:offering_list")

    if any(k in request.GET for k in _FILTER_KEYS):
        status_filter = (request.GET.get("status") or "active").strip()
        program_filter = (request.GET.get("program") or "").strip()
        category_filter = (request.GET.get("category") or "").strip()
        sort_by = (request.GET.get("sort") or "position").strip()
        q = (request.GET.get("q") or "").strip()
        request.session["cal_offerings_filters"] = {
            "status": status_filter,
            "program": program_filter,
            "category": category_filter,
            "sort": sort_by,
            "q": q,
        }
    else:
        saved = request.session.get("cal_offerings_filters")
        if isinstance(saved, dict):
            status_filter = (saved.get("status") or "active").strip()
            program_filter = (saved.get("program") or "").strip()
            category_filter = (saved.get("category") or "").strip()
            sort_by = (saved.get("sort") or "position").strip()
            q = (saved.get("q") or "").strip()
        else:
            status_filter = "active"
            draft_prog = Program.objects.filter(status__in=("draft", "preview")).order_by("position", "id").first()
            program_filter = str(draft_prog.id) if draft_prog else ""
            category_filter = ""
            sort_by = "position"
            q = ""
    if status_filter not in ("active", "inactive", "all"):
        status_filter = "active"

    sort_map = {
        "position": ("position", "title", "id"),
        "title": ("title", "id"),
        "-title": ("-title", "id"),
        "instructor": ("instructor_name", "title", "id"),
        "-created": ("-created_at", "-id"),
    }
    if sort_by not in sort_map:
        sort_by = "position"

    qs = OfferingTemplate.objects.select_related("category", "program", "user").prefetch_related("events")
    if not can_manage:
        irefs = _user_instructor_refs(request.user)
        q_own = Q(user=request.user)
        if irefs:
            q_own |= Q(instructor_ref__in=irefs)
        qs = qs.filter(q_own)
    if status_filter == "active":
        qs = qs.filter(is_active=True)
    elif status_filter == "inactive":
        qs = qs.filter(is_active=False)
    if program_filter == "default":
        qs = qs.filter(program__isnull=True)
    elif program_filter.isdigit():
        qs = qs.filter(program_id=int(program_filter))
    if category_filter == "none":
        qs = qs.filter(category__isnull=True)
    elif category_filter.isdigit():
        qs = qs.filter(category_id=int(category_filter))
    if q:
        qs = qs.filter(
            Q(title__icontains=q)
            | Q(instructor_name__icontains=q)
            | Q(description__icontains=q)
        )
    qs = qs.order_by(*sort_map[sort_by])

    import html as _html
    import re as _re
    from django.utils.html import strip_tags as _strip_tags
    offerings_list = list(qs)
    for obj in offerings_list:
        evs = sorted(obj.events.all(), key=lambda ev: ev.start_at)
        for ev in evs:
            ev.custom_dates_summary = ""
            if ev.recurrence_rule == "custom" and isinstance(ev.custom_dates_json, list) and len(ev.custom_dates_json) > 1:
                day_parts = []
                for cd in ev.custom_dates_json:
                    if isinstance(cd, dict) and cd.get("date"):
                        try:
                            d_o = datetime.strptime(str(cd["date"])[:10], "%Y-%m-%d").date()
                            day_parts.append(d_o.strftime("%d.%m."))
                        except ValueError:
                            pass
                if len(day_parts) > 1:
                    preview = " · ".join(day_parts[:4]) + (" …" if len(day_parts) > 4 else "")
                    ev.custom_dates_summary = f"{len(day_parts)} Kurstage: {preview}"
            elif ev.recurrence_rule == "daily" and ev.recurrence_until:
                s_d = timezone.localtime(ev.start_at).date()
                days_cnt = (ev.recurrence_until - s_d).days + 1
                if days_cnt >= 2:
                    ev.custom_dates_summary = f"{days_cnt} Tage: {s_d:%d.%m.} – {ev.recurrence_until:%d.%m.%Y}"
            elif ev.recurrence_rule in ("weekly", "monthly") and ev.recurrence_until:
                s_d = timezone.localtime(ev.start_at).date()
                ev.custom_dates_summary = f"Serie: {s_d:%d.%m.} – {ev.recurrence_until:%d.%m.%Y}"
        obj.sorted_events = evs
        raw_d = (obj.description or "").strip()
        if raw_d:
            txt = _html.unescape(_strip_tags(raw_d)).replace("\xa0", " ")
            obj.plain_description = _re.sub(r"\s+", " ", txt).strip()
        else:
            obj.plain_description = ""
        if apps.is_installed("site_kit"):
            try:
                obj.preview_url = reverse("site_kit:offering_preview", args=[obj.id])
            except Exception:
                obj.preview_url = ""
    from .holidays import DE_STATES
    from .services import check_course_consistency
    consistency_count = check_course_consistency()["total_issues"]
    categories = CalendarCategory.objects.filter(Q(user=request.user) | Q(is_shared=True)).distinct()
    return render(request, "cal_kit/offerings.html", {
        "offerings": offerings_list,
        "categories": categories,
        "programs": list(Program.objects.all()),
        "instructors": _get_domain_instructors(),
        "location_options": _get_domain_location_options(),
        "contract_options": get_contract_options(),
        "honorarium_mode_choices": HONORARIUM_MODE_CHOICES,
        "de_states": DE_STATES,
        "default_holiday_state": "DE-BW",
        "cal_labels": cal_labels,
        "cal_active_tab": "offerings",
        "consistency_issues_count": consistency_count,
        "can_access_offerings": True,
        "can_access_billing": _can_access_billing(request.user),
        "can_manage_offerings": can_manage,
        "can_approve_program": can_approve,
        "own_instructor_ref": own_ref,
        "own_instructor_name": own_name,
        "status_filter": status_filter,
        "program_filter": program_filter,
        "category_filter": category_filter,
        "sort_by": sort_by,
        "q": q,
    })


@login_required
def event_editor_view(request, pk=None):
    if not _can_write_calendar(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    ev = None
    if pk is not None:
        inst_refs = _user_instructor_refs(request.user)
        qs = CalendarEvent.objects.select_related("category", "media_asset")
        if _has_shared_editor_access(request.user):
            ev = get_object_or_404(qs, Q(pk=pk) & (Q(user=request.user) | Q(category__is_shared=True)))
        elif inst_refs:
            ev = get_object_or_404(qs, Q(pk=pk) & (Q(user=request.user) | Q(instructor_ref__in=inst_refs)))
        else:
            ev = get_object_or_404(qs, pk=pk, user=request.user)

    initial_asset = None
    image_url = ""
    image_orientation = "landscape"
    image_alt = ""
    if ev:
        if ev.media_asset_id and ev.media_asset:
            initial_asset = ev.media_asset.to_api_dict()
            image_url = ev.media_asset.get_variant("md").get("url") or ev.media_asset.url
            image_orientation = ev.media_asset.orientation or "landscape"
            image_alt = ev.media_asset.alt_text or ""
        elif ev.image:
            try:
                image_url = ev.image.url
            except Exception:
                image_url = ""

    now_local = timezone.localtime(timezone.now()).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    default_start = timezone.localtime(ev.start_at).strftime("%Y-%m-%dT%H:%M") if ev and ev.start_at else now_local.strftime("%Y-%m-%dT%H:%M")
    default_end = timezone.localtime(ev.end_at).strftime("%Y-%m-%dT%H:%M") if ev and ev.end_at else (now_local + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")

    live_url = ""
    if ev and ev.is_public and apps.is_installed("site_kit"):
        try:
            live_url = reverse("site_kit:event_detail", args=[ev.id])
        except Exception:
            live_url = ""

    categories = CalendarCategory.objects.filter(Q(user=request.user) | Q(is_shared=True)).distinct()
    return render(request, "cal_kit/event_editor.html", {
        "ev": ev,
        "categories": categories,
        "instructors": _get_domain_instructors(),
        "location_options": _get_domain_location_options(),
        "recurrence_choices": RECURRENCE_CHOICES,
        "cal_labels": get_cal_profile_labels(),
        "can_approve_program": _can_approve_program(request.user),
        "is_published": bool(ev.is_public) if ev else False,
        "default_start": default_start,
        "default_end": default_end,
        "image_url": image_url,
        "image_orientation": image_orientation,
        "image_alt": image_alt,
        "initial_asset_json": json.dumps(initial_asset) if initial_asset else "null",
        "back_url": reverse("cal_kit:calendar"),
        "live_url": live_url,
    })


@login_required
def offering_editor_view(request, pk=None):
    if not _can_access_offerings(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    cal_labels = get_cal_profile_labels()
    can_manage = _has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)
    can_approve = _can_approve_program(request.user)
    own_ref, own_name = _resolve_own_instructor(request.user)

    o = None
    if pk is not None:
        o = get_object_or_404(OfferingTemplate.objects.select_related("category", "program", "media_asset"), pk=pk)
        if o.user_id != request.user.id and not can_manage and o.instructor_ref not in _user_instructor_refs(request.user):
            return HttpResponse("Kein Zugriff.", status=403)

    initial_asset = None
    image_url = ""
    image_orientation = "landscape"
    image_alt = ""
    if o:
        if o.media_asset_id and o.media_asset:
            initial_asset = o.media_asset.to_api_dict()
            image_url = o.media_asset.get_variant("md").get("url") or o.media_asset.url
            image_orientation = o.media_asset.orientation or "landscape"
            image_alt = o.media_asset.alt_text or ""
        elif o.resolved_image_url:
            image_url = o.resolved_image_url

    live_url = ""
    if o and apps.is_installed("site_kit"):
        try:
            live_url = reverse("site_kit:offering_preview", args=[o.id])
        except Exception:
            live_url = ""

    categories = CalendarCategory.objects.filter(Q(user=request.user) | Q(is_shared=True)).distinct()
    return render(request, "cal_kit/offering_editor.html", {
        "o": o,
        "categories": categories,
        "programs": list(Program.objects.all()),
        "instructors": _get_domain_instructors(),
        "location_options": _get_domain_location_options(),
        "contract_options": get_contract_options(),
        "honorarium_mode_choices": HONORARIUM_MODE_CHOICES,
        "cal_labels": cal_labels,
        "can_manage_offerings": can_manage,
        "can_approve_program": can_approve,
        "own_instructor_ref": own_ref,
        "own_instructor_name": own_name,
        "is_published": bool(o.show_in_program) if o else True,
        "image_url": image_url,
        "image_orientation": image_orientation,
        "image_alt": image_alt,
        "initial_asset_json": json.dumps(initial_asset) if initial_asset else "null",
        "back_url": _offerings_list_url(request, anchor_id=o.id if o else None),
        "live_url": live_url,
    })


@login_required
@require_POST
def offering_reorder_view(request):
    if not (_has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)):
        return JsonResponse({"ok": False, "error": "Kein Zugriff."}, status=403)
    try:
        payload = json.loads(request.body.decode("utf-8"))
        ids = payload.get("ids") or []
    except Exception:
        ids = request.POST.getlist("ids[]") or request.POST.getlist("ids")
    pos = 10
    for raw_id in ids:
        if str(raw_id).isdigit():
            OfferingTemplate.objects.filter(pk=int(raw_id)).update(position=pos)
            pos += 10
    return JsonResponse({"ok": True})


@login_required
@require_POST
def offering_duplicate_view(request, pk):
    tpl = get_object_or_404(OfferingTemplate, pk=pk)
    if not _can_access_offerings(request.user) or not (_has_shared_editor_access(request.user) or tpl.user_id == request.user.id):
        return HttpResponse("Kein Zugriff.", status=403)
    base_title = f"{tpl.title[:148]} - Kopie"
    new_title = base_title
    n = 2
    while OfferingTemplate.objects.filter(title=new_title).exists():
        suffix = f" - Kopie {n}"
        new_title = f"{tpl.title[:160 - len(suffix)]}{suffix}"
        n += 1
    can_approve = _can_approve_program(request.user)
    dup = OfferingTemplate(
        user=request.user,
        category=tpl.category,
        program=tpl.program,
        title=new_title[:160],
        description=tpl.description,
        bring_along_note=tpl.bring_along_note,
        material_note=tpl.material_note,
        default_location=tpl.default_location,
        default_duration_minutes=tpl.default_duration_minutes,
        min_participants=tpl.min_participants,
        max_participants=tpl.max_participants,
        instructor_ref=tpl.instructor_ref,
        instructor_name=tpl.instructor_name,
        responsible_ref=tpl.responsible_ref,
        responsible_name=tpl.responsible_name,
        contract_ref=tpl.contract_ref,
        fee_amount=tpl.fee_amount,
        fee_non_member=tpl.fee_non_member,
        fee_reduced=tpl.fee_reduced,
        honorarium_amount=tpl.honorarium_amount,
        show_in_program=tpl.show_in_program if can_approve else False,
        approval_status=tpl.approval_status if can_approve else "pending",
        is_active=True,
        position=tpl.position + 1,
        image_url=tpl.image_url,
        media_asset=tpl.media_asset,
    )
    if tpl.image:
        try:
            with tpl.image.open("rb") as f:
                data = f.read()
            dup.image.save(os.path.basename(tpl.image.name), ContentFile(data), save=False)
        except Exception:
            pass
    dup.save()
    messages.success(request, f"Kopie „{dup.title}“ angelegt.")
    return redirect(_offerings_list_url(request, anchor_id=dup.id))


def _offerings_list_url(request, anchor_id=None):
    from urllib.parse import urlencode
    base = reverse("cal_kit:offering_list")
    saved = request.session.get("cal_offerings_filters") if hasattr(request, "session") else None
    params = {}
    if isinstance(saved, dict):
        for k in ("status", "program", "category", "sort", "q"):
            v = (saved.get(k) or "").strip()
            if v:
                params[k] = v
    qs = f"?{urlencode(params)}" if params else ""
    frag = f"#offering-{anchor_id}" if anchor_id else ""
    return f"{base}{qs}{frag}"


@login_required
@require_POST
def offering_toggle_active_view(request, pk):
    tpl = get_object_or_404(OfferingTemplate, pk=pk)
    if not _can_access_offerings(request.user) or not (_has_shared_editor_access(request.user) or tpl.user_id == request.user.id):
        return HttpResponse("Kein Zugriff.", status=403)
    tpl.is_active = not tpl.is_active
    tpl.save(update_fields=["is_active"])
    state_label = "aktiviert" if tpl.is_active else "deaktiviert"
    messages.success(request, f"„{tpl.title}“ {state_label}.")
    next_url = (request.POST.get("next") or "").strip()
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect(_offerings_list_url(request, anchor_id=tpl.id))


@login_required
@require_POST
def offering_create_event_view(request, pk):
    tpl = get_object_or_404(OfferingTemplate, pk=pk)
    if not _can_access_offerings(request.user) or not (_has_shared_editor_access(request.user) or tpl.user_id == request.user.id):
        return HttpResponse("Kein Zugriff.", status=403)
    start_date_raw = (request.POST.get("start_date") or "").strip()
    start_time_raw = (request.POST.get("start_time") or "").strip()
    end_time_raw = (request.POST.get("end_time") or "").strip()

    if start_date_raw:
        st_time = start_time_raw or "10:00"
        start_dt = _parse_dt(f"{start_date_raw}T{st_time}")
        if start_dt and end_time_raw:
            end_dt = _parse_dt(f"{start_date_raw}T{end_time_raw}")
        else:
            end_dt = None
    else:
        start_dt = _parse_dt(request.POST.get("start_at") or "")
        end_dt = _parse_dt(request.POST.get("end_at") or "")

    if not start_dt:
        start_dt = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=7)
    if not end_dt or end_dt <= start_dt:
        end_dt = start_dt + timedelta(minutes=tpl.default_duration_minutes or 120)

    r_ref = (request.POST.get("resource_ref") or "").strip()[:64]
    loc = (request.POST.get("location") or "").strip()[:140]
    if r_ref and not loc:
        for opt in _get_domain_location_options():
            if opt["ref"] == r_ref:
                loc = opt["label"][:140]
                break
    if not loc:
        loc = tpl.default_location[:140]

    rule = (request.POST.get("recurrence_rule") or "none").strip()
    is_multiday_mode = rule == "multiday"
    if is_multiday_mode:
        rule = "daily"
    if rule not in dict(RECURRENCE_CHOICES):
        rule = "none"
    try:
        interval = max(1, min(99, int(request.POST.get("recurrence_interval") or 1)))
    except (TypeError, ValueError):
        interval = 1

    wd_list = [d.strip() for d in request.POST.getlist("recurrence_weekdays") if d.strip().isdigit() and 0 <= int(d.strip()) <= 6]
    if not wd_list:
        raw_wd = (request.POST.get("recurrence_weekdays") or "").strip()
        wd_list = [d.strip() for d in raw_wd.split(",") if d.strip().isdigit() and 0 <= int(d.strip()) <= 6]
    if rule == "weekly" and not wd_list:
        wd_list = [str(timezone.localtime(start_dt).weekday())]
    weekdays_str = ",".join(wd_list) if rule == "weekly" else ""

    until_date = None
    until_raw = (request.POST.get("recurrence_until") or "").strip()
    repeat_raw = (request.POST.get("repeat_count") or "").strip()
    multiday_raw = (request.POST.get("multiday_days") or "").strip()
    if is_multiday_mode:
        cnt = max(2, min(30, int(multiday_raw))) if multiday_raw.isdigit() else 2
        until_date = timezone.localtime(start_dt).date() + timedelta(days=cnt - 1)
    elif until_raw:
        try:
            until_date = datetime.fromisoformat(until_raw).date()
        except Exception:
            until_date = None
    elif rule != "none" and repeat_raw.isdigit() and int(repeat_raw) > 1:
        cnt = min(104, int(repeat_raw))
        base_d = timezone.localtime(start_dt).date()
        if rule == "daily":
            until_date = base_d + timedelta(days=(cnt - 1) * interval)
        elif rule == "weekly":
            per_week = max(1, len(wd_list))
            weeks_needed = max(0, (cnt - 1) // per_week)
            until_date = base_d + timedelta(weeks=weeks_needed * interval, days=6)
        elif rule == "monthly":
            until_date = base_d + timedelta(days=31 * (cnt - 1) * interval)
        elif rule == "yearly":
            until_date = base_d + timedelta(days=366 * (cnt - 1) * interval)

    custom_dates = []
    skip_holidays = bool(request.POST.get("skip_holidays"))
    holiday_state = (request.POST.get("holiday_state") or "DE-BW").strip().upper()
    if rule == "weekly" and skip_holidays and repeat_raw.isdigit() and int(repeat_raw) >= 1:
        from .holidays import generate_series_dates_excluding_holidays
        wds_int = [int(x) for x in wd_list if x.isdigit()]
        gen_dates = generate_series_dates_excluding_holidays(
            timezone.localtime(start_dt).date(),
            wds_int,
            int(repeat_raw),
            state_code=holiday_state,
            interval=interval,
        )
        if gen_dates:
            st_hm = timezone.localtime(start_dt).strftime("%H:%M")
            en_hm = timezone.localtime(end_dt).strftime("%H:%M")
            custom_dates = [{"date": d.strftime("%Y-%m-%d"), "start": st_hm, "end": en_hm} for d in gen_dates]
            rule = "custom"
            until_date = None
            weekdays_str = ""
    elif rule == "custom":
        custom_dates = _parse_custom_dates_from_post(
            request,
            start_dt,
            end_dt,
            include_start=bool((request.POST.get("start_date") or "").strip()),
        )
    if custom_dates:
        f_start = _parse_dt(f"{custom_dates[0]['date']}T{custom_dates[0]['start']}")
        f_end = _parse_dt(f"{custom_dates[0]['date']}T{custom_dates[0]['end']}")
        if f_start:
            start_dt = f_start
        if f_end and f_end > start_dt:
            end_dt = f_end

    ev = CalendarEvent.objects.create(
        user=request.user,
        category=tpl.category,
        offering_template=tpl,
        title=(request.POST.get("title") or tpl.title)[:140],
        start_at=start_dt,
        end_at=end_dt,
        location=loc,
        resource_ref=r_ref,
        instructor_ref=tpl.instructor_ref,
        instructor_name=tpl.instructor_name,
        responsible_ref=tpl.responsible_ref,
        responsible_name=tpl.responsible_name,
        contract_ref=tpl.contract_ref,
        fee_amount=tpl.fee_amount,
        max_participants=tpl.max_participants,
        allow_registration=True,
        is_public=True,
        description=tpl.description,
        color_state=tpl.category.color_state if tpl.category else 1,
        recurrence_rule=rule,
        recurrence_interval=interval,
        recurrence_until=until_date,
        recurrence_weekdays=weekdays_str,
        custom_dates_json=custom_dates,
    )
    messages.success(request, f"Termin „{ev.title}“ aus Vorlage erstellt.")
    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
@require_POST
def offering_approve_view(request, pk):
    if not _can_approve_program(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    tpl = get_object_or_404(OfferingTemplate, pk=pk)
    tpl.approval_status = "approved"
    tpl.show_in_program = True
    tpl.is_active = True
    tpl.save(update_fields=["approval_status", "show_in_program", "is_active"])
    messages.success(request, f"„{tpl.title}“ freigegeben und im Programm veröffentlicht.")
    return redirect(_offerings_list_url(request, anchor_id=tpl.id))


@login_required
@require_POST
def offering_delete_view(request, pk):
    tpl = get_object_or_404(OfferingTemplate, pk=pk)
    if not _can_access_offerings(request.user) or (tpl.user_id != request.user.id and not _has_shared_editor_access(request.user)):
        return HttpResponse("Kein Zugriff.", status=403)
    tpl.delete()
    messages.success(request, "Vorlage gelöscht.")
    return redirect(_offerings_list_url(request))


@login_required
def program_list_view(request):
    if not (_has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False)):
        return HttpResponse("Kein Zugriff.", status=403)
    if request.method == "POST":
        action = (request.POST.get("action") or "create").strip()
        if action == "create":
            title = (request.POST.get("title") or "").strip()[:140]
            if title:
                try:
                    pos = int(request.POST.get("position") or 0)
                except (TypeError, ValueError):
                    pos = 0
                raw_st = (request.POST.get("status") or "draft").strip()
                valid_statuses = dict(Program.STATUS_CHOICES)
                prog_status = raw_st if raw_st in valid_statuses else "draft"
                is_pub = prog_status in ("preview", "published")
                cm = (request.POST.get("card_mode") or "equal_max").strip()
                if cm not in dict(Program.CARD_MODE_CHOICES):
                    cm = "equal_max"
                p = Program.objects.create(
                    title=title,
                    description=(request.POST.get("description") or "").strip(),
                    card_mode=cm,
                    status=prog_status,
                    show_in_nav=False if prog_status == "archived" else (request.POST.get("show_in_nav") == "on"),
                    is_public=is_pub,
                    is_featured=request.POST.get("is_featured") == "on",
                    position=pos,
                )
                messages.success(request, f"Programm „{p.title}“ erstellt.")
        elif action == "update":
            from django.utils.text import slugify
            prog = get_object_or_404(Program, pk=request.POST.get("program_id"))
            old_slug = prog.slug
            title = (request.POST.get("title") or "").strip()[:140]
            if title:
                prog.title = title
            if "slug" in request.POST:
                raw_slug = (request.POST.get("slug") or "").strip()
                base_slug = slugify(raw_slug) if raw_slug else (slugify(prog.title) or "programm")
                cand = base_slug[:160]
                idx = 2
                while Program.objects.filter(slug=cand).exclude(pk=prog.pk).exists():
                    cand = f"{base_slug[:150]}-{idx}"
                    idx += 1
                prog.slug = cand
            prog.description = (request.POST.get("description") or "").strip()
            cm = (request.POST.get("card_mode") or "equal_max").strip()
            if cm in dict(Program.CARD_MODE_CHOICES):
                prog.card_mode = cm
            try:
                prog.position = int(request.POST.get("position") or 0)
            except (TypeError, ValueError):
                pass
            prog.show_in_nav = request.POST.get("show_in_nav") == "on"
            raw_st = (request.POST.get("status") or "").strip()
            if raw_st in dict(Program.STATUS_CHOICES):
                prog.status = raw_st
                prog.is_public = raw_st in ("preview", "published")
                if raw_st == "archived":
                    prog.show_in_nav = False
            prog.is_featured = request.POST.get("is_featured") == "on"
            if "budget_amount" in request.POST:
                prog.budget_amount = parse_decimal_or_none(request.POST.get("budget_amount"))
            prog.save()
            if apps.is_installed("site_kit"):
                try:
                    from site_kit.models import PublicPage, SiteConfig
                    old_page = PublicPage.objects.filter(slug=f"programm-{old_slug}").first()
                    if old_page:
                        new_page_slug = f"programm-{prog.slug}"
                        if old_slug != prog.slug and not PublicPage.objects.filter(slug=new_page_slug).exclude(pk=old_page.pk).exists():
                            old_page.slug = new_page_slug
                        old_page.title = prog.title[:160]
                        old_page.save(update_fields=["slug", "title"])
                        for blk in old_page.blocks.filter(block_type="annual_program"):
                            bcfg = dict(blk.config_json) if isinstance(blk.config_json, dict) else {}
                            bcfg["program_slug"] = prog.slug
                            blk.config_json = bcfg
                            blk.save(update_fields=["config_json"])
                    sc = SiteConfig.get_solo()
                    nav_cfg = dict(sc.nav_config_json) if isinstance(sc.nav_config_json, dict) else {}
                    nav_items = dict(nav_cfg.get("items") or {}) if isinstance(nav_cfg.get("items"), dict) else {}
                    old_nav_key = f"program:{old_slug}"
                    new_nav_key = f"program:{prog.slug}"
                    if old_nav_key in nav_items or new_nav_key in nav_items:
                        entry = dict(nav_items.pop(old_nav_key, None) or nav_items.get(new_nav_key) or {})
                        entry["visible"] = prog.show_in_nav
                        nav_items[new_nav_key] = entry
                        nav_cfg["items"] = nav_items
                        sc.nav_config_json = nav_cfg
                        sc.save(update_fields=["nav_config_json"])
                except Exception:
                    pass
            messages.success(request, f"Programm „{prog.title}“ aktualisiert.")
        elif action == "duplicate":
            src = get_object_or_404(Program, pk=request.POST.get("program_id"))
            base_title = f"{src.title[:128]} – Kopie"
            new_title = base_title
            n = 2
            while Program.objects.filter(title=new_title).exists():
                suffix = f" – Kopie {n}"
                new_title = f"{src.title[:140 - len(suffix)]}{suffix}"
                n += 1
            dup_prog = Program.objects.create(
                title=new_title[:140],
                description=src.description,
                card_mode=src.card_mode,
                status="draft",
                show_in_nav=False,
                is_public=False,
                is_featured=False,
                position=src.position + 1,
            )
            if src.slug == "jahresprogramm":
                src_offerings = OfferingTemplate.objects.filter(
                    Q(program=src) | Q(program__isnull=True), is_active=True
                ).order_by("position", "title", "id")
            else:
                src_offerings = OfferingTemplate.objects.filter(
                    program=src, is_active=True
                ).order_by("position", "title", "id")
            copied = 0
            for tpl in src_offerings:
                new_off = OfferingTemplate(
                    user=request.user,
                    program=dup_prog,
                    category=tpl.category,
                    title=tpl.title,
                    description=tpl.description,
                    bring_along_note=tpl.bring_along_note,
                    material_note=tpl.material_note,
                    default_location=tpl.default_location,
                    default_duration_minutes=tpl.default_duration_minutes,
                    min_participants=tpl.min_participants,
                    max_participants=tpl.max_participants,
                    instructor_ref=tpl.instructor_ref,
                    instructor_name=tpl.instructor_name,
                    responsible_ref=tpl.responsible_ref,
                    responsible_name=tpl.responsible_name,
                    contract_ref=tpl.contract_ref,
                    fee_amount=tpl.fee_amount,
                    fee_non_member=tpl.fee_non_member,
                    fee_reduced=tpl.fee_reduced,
                    honorarium_amount=tpl.honorarium_amount,
                    show_in_program=tpl.show_in_program,
                    approval_status=tpl.approval_status,
                    is_active=True,
                    position=tpl.position,
                    image_url=tpl.image_url,
                    media_asset=tpl.media_asset,
                )
                if tpl.image:
                    try:
                        with tpl.image.open("rb") as f:
                            data = f.read()
                        new_off.image.save(os.path.basename(tpl.image.name), ContentFile(data), save=False)
                    except Exception:
                        pass
                new_off.save()
                copied += 1
            messages.success(request, f"Programm „{dup_prog.title}“ als Entwurf mit {copied} Vorlagen angelegt.")
        elif action == "archive":
            prog = get_object_or_404(Program, pk=request.POST.get("program_id"))
            prog.status = "archived"
            prog.is_public = False
            prog.show_in_nav = False
            prog.save(update_fields=["status", "is_public", "show_in_nav"])
            messages.success(request, f"Programm „{prog.title}“ archiviert.")
        elif action == "restore":
            prog = get_object_or_404(Program, pk=request.POST.get("program_id"))
            prog.status = "draft"
            prog.is_public = False
            prog.save(update_fields=["status", "is_public"])
            messages.success(request, f"Programm „{prog.title}“ als Entwurf wiederhergestellt.")
        elif action == "delete":
            prog = get_object_or_404(Program, pk=request.POST.get("program_id"))
            title = prog.title
            prog.delete()
            messages.success(request, f"Programm „{title}“ gelöscht.")
        return redirect("cal_kit:program_list")

    cal_labels = get_cal_profile_labels()
    programs = list(Program.objects.all())
    active_programs = []
    archived_programs = []
    for pr in programs:
        if pr.slug == "jahresprogramm":
            pr_qs = OfferingTemplate.objects.filter(
                Q(program=pr) | Q(program__isnull=True), is_active=True
            )
        else:
            pr_qs = OfferingTemplate.objects.filter(program=pr, is_active=True)
        pr.offering_count = pr_qs.count()
        pr.scheduled_count = pr_qs.filter(events__isnull=False).distinct().count()
        pr.public_scheduled_count = pr_qs.filter(events__is_public=True).distinct().count()
        pr.unscheduled_count = max(0, pr.offering_count - pr.scheduled_count)
        if getattr(pr, "status", "published") == "archived":
            archived_programs.append(pr)
        else:
            active_programs.append(pr)
    from .services import check_course_consistency
    consistency_count = check_course_consistency()["total_issues"]
    return render(request, "cal_kit/programs.html", {
        "active_programs": active_programs,
        "archived_programs": archived_programs,
        "program_card_mode_choices": Program.CARD_MODE_CHOICES,
        "program_status_choices": Program.STATUS_CHOICES,
        "has_site_kit": apps.is_installed("site_kit"),
        "cal_labels": cal_labels,
        "cal_active_tab": "programs",
        "consistency_issues_count": consistency_count,
        "can_access_offerings": _can_access_offerings(request.user),
        "can_access_billing": _can_access_billing(request.user),
        "can_manage_offerings": True,
    })


@login_required
def course_consistency_view(request):
    if not _can_access_offerings(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    from .services import check_course_consistency, fix_course_consistency

    if request.method == "POST":
        fix_type = (request.POST.get("fix_type") or "all").strip()
        raw_tid = (request.POST.get("target_id") or "").strip()
        raw_tpl_id = (request.POST.get("template_id") or "").strip()
        tid = int(raw_tid) if raw_tid.isdigit() else None
        tpl_id = int(raw_tpl_id) if raw_tpl_id.isdigit() else None
        if fix_type == "delete_event" and tid:
            ev = CalendarEvent.objects.filter(pk=tid).first()
            if ev:
                title = ev.title
                ev.delete()
                messages.success(request, f"Termin „{title}“ wurde gelöscht.")
            else:
                messages.info(request, "Termin wurde bereits gelöscht.")
            return redirect("cal_kit:course_consistency")
        res = fix_course_consistency(fix_type=fix_type, target_id=tid, template_id=tpl_id)
        parts = []
        if res["deleted_ghosts"]:
            parts.append(f"{res['deleted_ghosts']} Geister-Termin(e) bereinigt")
        if res["linked_events"]:
            parts.append(f"{res['linked_events']} Termin(e) verknüpft")
        if res["published_events"]:
            parts.append(f"{res['published_events']} Termin(e) freigeschaltet")
        if parts:
            messages.success(request, "Verknüpfungs-Check: " + ", ".join(parts) + ".")
        else:
            messages.info(request, "Keine automatisch behebbaren Lücken gefunden.")
        return redirect("cal_kit:course_consistency")

    report = check_course_consistency()
    return render(request, "cal_kit/consistency.html", {
        "report": report,
        "cal_labels": get_cal_profile_labels(),
        "cal_active_tab": "offerings",
        "can_access_offerings": True,
        "can_access_billing": _can_access_billing(request.user),
    })


@login_required
def billing_overview_view(request):
    if not _can_access_billing(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    cal_labels = get_cal_profile_labels()
    can_manage = _has_billing_manage_access(request.user) or getattr(request.user, "is_staff", False)
    qs = CalendarEvent.objects.select_related("category", "offering_template").filter(
        Q(offering_template__isnull=False) | Q(allow_registration=True)
    )
    if not can_manage:
        irefs = _user_instructor_refs(request.user)
        q_own = Q(user=request.user)
        if irefs:
            q_own |= Q(instructor_ref__in=irefs) | Q(responsible_ref__in=irefs)
        qs = qs.filter(q_own)
    year_filter = (request.GET.get("year") or "").strip()
    available_years = sorted(
        {d.year for d in qs.dates("start_at", "year")} | {timezone.localdate().year},
        reverse=True,
    )
    if year_filter.isdigit():
        qs = qs.filter(start_at__year=int(year_filter))
    rows = []
    total_expected = 0
    total_paid = 0
    total_net = 0
    for ev in qs.order_by("-start_at")[:100]:
        summary = get_event_billing_summary(ev)
        rows.append({"event": ev, "summary": summary})
        total_expected += summary["expected_revenue"]
        total_paid += summary["paid_revenue"]
        total_net += summary["net_result"]

    program_rows = []
    if can_manage:
        for pr in Program.objects.exclude(status="archived").order_by("position", "title"):
            ps = get_program_billing_summary(pr)
            if ps["event_count"] > 0 or ps["budget"] > 0 or ps["extra_expenses"] > 0 or ps["extra_income"] > 0:
                program_rows.append(ps)

    return render(request, "cal_kit/billing_overview.html", {
        "rows": rows,
        "program_rows": program_rows,
        "total_expected": total_expected,
        "total_paid": total_paid,
        "total_net": total_net,
        "cal_labels": cal_labels,
        "cal_active_tab": "billing",
        "can_access_offerings": _can_access_offerings(request.user),
        "can_access_billing": True,
        "can_manage_offerings": _has_shared_editor_access(request.user) or getattr(request.user, "is_staff", False),
        "year_filter": year_filter,
        "available_years": available_years,
    })


def _parse_custom_dates_from_post(request, fallback_start, fallback_end, include_start: bool = False) -> list:
    dates = request.POST.getlist("custom_date")
    starts = request.POST.getlist("custom_start")
    ends = request.POST.getlist("custom_end")
    def_s = timezone.localtime(fallback_start).strftime("%H:%M") if fallback_start else "16:00"
    def_e = timezone.localtime(fallback_end).strftime("%H:%M") if fallback_end else "19:00"
    rows = []
    seen = set()
    if include_start and fallback_start:
        fs_d = timezone.localtime(fallback_start).strftime("%Y-%m-%d")
        seen.add((fs_d, def_s))
        rows.append({"date": fs_d, "start": def_s, "end": def_e})
    for idx, d_raw in enumerate(dates):
        d_str = (d_raw or "").strip()[:10]
        if not d_str:
            continue
        try:
            datetime.strptime(d_str, "%Y-%m-%d")
        except ValueError:
            continue
        st = (starts[idx] if idx < len(starts) else def_s).strip()[:5] or def_s
        en = (ends[idx] if idx < len(ends) else def_e).strip()[:5] or def_e
        key = (d_str, st)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"date": d_str, "start": st, "end": en})
    if not rows and fallback_start:
        rows.append({
            "date": timezone.localtime(fallback_start).strftime("%Y-%m-%d"),
            "start": def_s,
            "end": def_e,
        })
    rows.sort(key=lambda x: (x["date"], x["start"]))
    return rows


def _build_event_session_rows(ev: CalendarEvent) -> list:
    win_s = ev.start_at - timedelta(days=1)
    win_e = ev.start_at + timedelta(days=730)
    exc_map = {e.original_start: e for e in ev.exceptions.all()}
    # Collect planned occurrences without filtering out cancelled ones by temporarily reading raw + exceptions
    rows = []
    if ev.recurrence_rule == "custom":
        tz = ev.start_at.tzinfo
        duration = ev.end_at - ev.start_at
        for item in (ev.custom_dates_json or []):
            if not isinstance(item, dict) or not item.get("date"):
                continue
            try:
                d_obj = datetime.strptime(str(item["date"])[:10], "%Y-%m-%d").date()
                st_str = str(item.get("start") or "16:00")
                en_str = str(item.get("end") or "19:00")
                hh, mm = [int(x) for x in st_str.split(":", 1)]
                eh, em = [int(x) for x in en_str.split(":", 1)]
                dt_s = datetime.combine(d_obj, datetime.min.time()).replace(hour=hh, minute=mm)
                dt_e = datetime.combine(d_obj, datetime.min.time()).replace(hour=eh, minute=em)
                if tz:
                    dt_s = dt_s.replace(tzinfo=tz)
                    dt_e = dt_e.replace(tzinfo=tz)
                if dt_e <= dt_s:
                    dt_e = dt_s + duration
            except Exception:
                continue
            exc = exc_map.get(dt_s)
            rows.append({
                "original_start": dt_s,
                "iso": dt_s.isoformat(),
                "start": (exc.new_start or dt_s) if exc else dt_s,
                "end": (exc.new_end or dt_e) if exc else dt_e,
                "status": "cancelled" if (exc and exc.cancelled) else ("moved" if (exc and (exc.new_start or exc.new_end)) else "planned"),
            })
        return rows

    # Regular or single event
    active_occ = list(ev.get_occurrences(win_s, win_e, max_count=120))
    seen_orig = set()
    for st, en, _title in active_occ:
        rows.append({
            "original_start": st,
            "iso": st.isoformat(),
            "start": st,
            "end": en,
            "status": "planned",
        })
        seen_orig.add(st)
    for orig_dt, exc in exc_map.items():
        if orig_dt not in seen_orig:
            rows.append({
                "original_start": orig_dt,
                "iso": orig_dt.isoformat(),
                "start": exc.new_start or orig_dt,
                "end": exc.new_end or (orig_dt + (ev.end_at - ev.start_at)),
                "status": "cancelled" if exc.cancelled else "moved",
            })
    rows.sort(key=lambda r: r["original_start"])
    return rows


@login_required
def event_billing_view(request, pk):
    if not _can_access_billing(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    ev = get_object_or_404(CalendarEvent.objects.select_related("category", "offering_template"), pk=pk)
    can_manage = _has_billing_manage_access(request.user) or ev.user_id == request.user.id
    if not can_manage and ev.instructor_ref not in _user_instructor_refs(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    summary = get_event_billing_summary(ev)
    sessions = _build_event_session_rows(ev)
    total_sessions = len(sessions)
    active_sessions = sum(1 for s in sessions if s["status"] != "cancelled")
    prorated_honorarium = (
        (summary["honorarium"] * active_sessions / total_sessions)
        if total_sessions > 0 and active_sessions < total_sessions
        else summary["honorarium"]
    )
    prorated_fee = (
        (summary["fee_per_person"] * active_sessions / total_sessions)
        if total_sessions > 0 and active_sessions < total_sessions
        else summary["fee_per_person"]
    )
    recipient_emails = []
    unpaid_emails = []
    for e in summary["entries"]:
        if (e.status or "").lower() in ("abgesagt", "abgelehnt"):
            continue
        em = ((e.custom_data_json or {}).get("absender_email") or (e.custom_data_json or {}).get("email") or "").strip()
        if em and "@" in em:
            if em not in recipient_emails:
                recipient_emails.append(em)
            if not bool((e.custom_data_json or {}).get("is_paid")) and em not in unpaid_emails:
                unpaid_emails.append(em)

    c_date = (request.GET.get("cancelled_date") or "").strip()
    r_date = (request.GET.get("replacement_date") or "").strip()
    if c_date and r_date:
        default_subject = f"Terminänderung: {ev.title} (Ersatztermin {r_date})"
        default_body = (
            f"Guten Tag,\n\n"
            f"leider muss der Kurstermin „{ev.title}“ am {c_date} (z. B. krankheitsbedingt) ausfallen.\n"
            f"Als Ersatztermin wurde der {r_date} angesetzt.\n\n"
            f"Vielen Dank für Ihr Verständnis!\n"
            f"{ev.responsible_name or ev.instructor_name or ''}"
        ).strip()
    elif c_date:
        default_subject = f"Terminausfall: {ev.title} am {c_date}"
        default_body = (
            f"Guten Tag,\n\n"
            f"leider muss der Kurstermin „{ev.title}“ am {c_date} ausfallen.\n"
            f"Die anteilige Kursgebühr wird selbstverständlich gutgeschrieben/erstattet.\n\n"
            f"Vielen Dank für Ihr Verständnis!\n"
            f"{ev.responsible_name or ev.instructor_name or ''}"
        ).strip()
    else:
        default_subject = f"Information zum Kurs: {ev.title}"
        default_body = f"Guten Tag,\n\nhiermit informieren wir Sie über den Kurs „{ev.title}“:\n\n"

    unpaid_default_subject = f"Zahlungserinnerung: {ev.title}"
    unpaid_default_body = (
        f"Guten Tag,\n\n"
        f"für Ihre Anmeldung zu „{ev.title}“ ({timezone.localtime(ev.start_at).strftime('%d.%m.%Y')}) "
        f"ist nach aktuellem Stand noch die Teilnahmegebühr offen.\n"
        f"Falls Sie bereits überwiesen haben, betrachten Sie diese Nachricht bitte als gegenstandslos.\n\n"
        f"Vielen Dank!\n"
        f"{ev.responsible_name or ev.instructor_name or ''}"
    ).strip()

    can_write_finance = False
    if apps.is_installed("finance_kit"):
        try:
            from finance_kit.views import _has_finance_access
            can_write_finance = _has_finance_access(request.user, write=True)
        except Exception:
            pass

    return render(request, "cal_kit/event_billing.html", {
        "event": ev,
        "summary": summary,
        "sessions": sessions,
        "total_sessions": total_sessions,
        "active_sessions": active_sessions,
        "prorated_honorarium": prorated_honorarium,
        "prorated_fee": prorated_fee,
        "recipient_count": len(recipient_emails),
        "unpaid_recipient_count": len(unpaid_emails),
        "default_notify_subject": default_subject,
        "default_notify_body": default_body,
        "unpaid_default_subject": unpaid_default_subject,
        "unpaid_default_body": unpaid_default_body,
        "open_notify": request.GET.get("open_notify") == "1",
        "has_finance_kit": apps.is_installed("finance_kit"),
        "can_write_finance": can_write_finance,
        "can_manage_billing": can_manage,
        "honorarium_mode_choices": HONORARIUM_MODE_CHOICES,
        "cal_labels": get_cal_profile_labels(),
        "cal_active_tab": "billing",
    })


@login_required
@require_POST
def event_session_action_view(request, pk):
    ev = get_object_or_404(CalendarEvent, pk=pk)
    can_manage = _has_shared_editor_access(request.user) or ev.user_id == request.user.id
    if not can_manage and ev.instructor_ref not in _user_instructor_refs(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    action_type = (request.POST.get("action_type") or "").strip()
    orig_raw = (request.POST.get("original_start") or "").strip()
    orig_dt = _parse_dt(orig_raw)
    if not orig_dt:
        messages.error(request, "Ungültiges Termindatum.")
        return redirect("cal_kit:event_billing", pk=ev.id)

    if action_type == "restore":
        CalendarEventException.objects.filter(event=ev, original_start=orig_dt).delete()
        messages.success(request, "Kurstag wiederhergestellt.")
        return redirect("cal_kit:event_billing", pk=ev.id)

    if action_type in ("cancel_only", "cancel_append"):
        CalendarEventException.objects.update_or_create(
            event=ev,
            original_start=orig_dt,
            defaults={"cancelled": True},
        )
        c_label = timezone.localtime(orig_dt).strftime("%d.%m.%Y")
        if action_type == "cancel_append":
            repl_raw = (request.POST.get("replacement_date") or "").strip()
            sessions = _build_event_session_rows(ev)
            last_dt = max((s["original_start"] for s in sessions), default=ev.start_at)
            step_days = 1 if ev.recurrence_rule == "daily" else (30 if ev.recurrence_rule == "monthly" else 7)
            if repl_raw:
                try:
                    repl_d = datetime.strptime(repl_raw[:10], "%Y-%m-%d").date()
                except ValueError:
                    repl_d = timezone.localtime(last_dt).date() + timedelta(days=step_days)
            else:
                repl_d = timezone.localtime(last_dt).date() + timedelta(days=step_days)

            if ev.recurrence_rule == "custom":
                dates = list(ev.custom_dates_json or [])
                st_str = timezone.localtime(orig_dt).strftime("%H:%M")
                en_str = timezone.localtime(orig_dt + (ev.end_at - ev.start_at)).strftime("%H:%M")
                dates.append({"date": repl_d.isoformat(), "start": st_str, "end": en_str})
                dates.sort(key=lambda x: (x.get("date", ""), x.get("start", "")))
                ev.custom_dates_json = dates
                ev.save(update_fields=["custom_dates_json"])
            else:
                if ev.recurrence_rule == "none":
                    ev.recurrence_rule = "custom"
                    st_str = timezone.localtime(ev.start_at).strftime("%H:%M")
                    en_str = timezone.localtime(ev.end_at).strftime("%H:%M")
                    ev.custom_dates_json = [
                        {"date": timezone.localtime(ev.start_at).date().isoformat(), "start": st_str, "end": en_str},
                        {"date": repl_d.isoformat(), "start": st_str, "end": en_str},
                    ]
                    ev.save(update_fields=["recurrence_rule", "custom_dates_json"])
                else:
                    base_until = ev.recurrence_until or timezone.localtime(last_dt).date()
                    ev.recurrence_until = max(base_until + timedelta(days=step_days), repl_d)
                    ev.save(update_fields=["recurrence_until"])
            r_label = repl_d.strftime("%d.%m.%Y")
            messages.success(request, f"Kurstag {c_label} abgesagt und Ersatztermin am {r_label} angehängt.")
            return redirect(
                f"{reverse('cal_kit:event_billing', args=[ev.id])}?open_notify=1&cancelled_date={c_label}&replacement_date={r_label}"
            )
        messages.success(request, f"Kurstag {c_label} als ausgefallen markiert (anteilige Vergütung aktiv).")
        return redirect(f"{reverse('cal_kit:event_billing', args=[ev.id])}?open_notify=1&cancelled_date={c_label}")

    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
@require_POST
def event_notify_participants_view(request, pk):
    from django.conf import settings as django_settings
    from django.core.mail import EmailMessage

    ev = get_object_or_404(CalendarEvent, pk=pk)
    can_manage = _has_shared_editor_access(request.user) or ev.user_id == request.user.id
    if not can_manage and ev.instructor_ref not in _user_instructor_refs(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    subject = (request.POST.get("subject") or "").strip()[:180] or f"Information: {ev.title}"
    body = (request.POST.get("body") or "").strip()
    if not body:
        messages.error(request, "Bitte einen Nachrichtentext eingeben.")
        return redirect("cal_kit:event_billing", pk=ev.id)

    target = (request.POST.get("target") or "all").strip().lower()
    summary = get_event_billing_summary(ev)
    emails = []
    for e in summary["entries"]:
        if (e.status or "").lower() in ("abgesagt", "abgelehnt"):
            continue
        if target == "unpaid" and bool((e.custom_data_json or {}).get("is_paid")):
            continue
        em = ((e.custom_data_json or {}).get("absender_email") or (e.custom_data_json or {}).get("email") or "").strip()
        if em and "@" in em and em not in emails:
            emails.append(em)

    if not emails:
        messages.warning(request, "Keine gültigen Teilnehmer-E-Mail-Adressen gefunden.")
        return redirect("cal_kit:event_billing", pk=ev.id)

    try:
        from design_studio.branding import send_branded_email
        send_branded_email(subject=subject, body=body, bcc=emails, channel="email")
    except Exception:
        from_email = getattr(django_settings, "DEFAULT_FROM_EMAIL", "noreply@example.org")
        msg = EmailMessage(subject=subject, body=body, from_email=from_email, to=[from_email], bcc=emails)
        msg.send(fail_silently=False)
    messages.success(request, f"Benachrichtigung an {len(emails)} Teilnehmer versendet.")
    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
def event_billing_csv_view(request, pk):
    if not _can_access_billing(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    ev = get_object_or_404(CalendarEvent.objects.select_related("category", "offering_template"), pk=pk)
    can_manage = _has_billing_manage_access(request.user) or ev.user_id == request.user.id
    if not can_manage and ev.instructor_ref not in _user_instructor_refs(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    summary = get_event_billing_summary(ev)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="abrechnung-{ev.id}.csv"'
    resp.write("\ufeff")
    writer = csv.writer(resp, delimiter=";")
    writer.writerow(["Name", "E-Mail", "Status", "Bezahlt", "Gebühr (€)"])
    for e in summary["entries"]:
        data = e.custom_data_json or {}
        is_paid = bool(data.get("is_paid"))
        email = data.get("absender_email") or data.get("email") or ""
        writer.writerow([
            data.get("absender_name") or e.title,
            email,
            e.status,
            "Ja" if is_paid else "Nein",
            f"{summary['fee_per_person']:.2f}" if (e.status or "").lower() not in ("abgesagt", "abgelehnt") else "0.00",
        ])
    return resp


@login_required
def event_credit_note_pdf_view(request, pk):
    if not _can_access_billing(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    ev = get_object_or_404(CalendarEvent.objects.select_related("category", "offering_template"), pk=pk)
    can_manage = _has_billing_manage_access(request.user) or ev.user_id == request.user.id
    if not can_manage and ev.instructor_ref not in _user_instructor_refs(request.user):
        return HttpResponse("Kein Zugriff.", status=403)
    summary = get_event_billing_summary(ev)

    instructor_address = ""
    instructor_tax_id = ""
    if ev.instructor_ref and ev.instructor_ref.startswith("person:") and apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import Person
            pid = int(ev.instructor_ref.split(":", 1)[1])
            p = Person.objects.prefetch_related("addresses").filter(pk=pid).first()
            if p:
                instructor_tax_id = p.tax_id
                addr = p.addresses.first()
                if addr:
                    instructor_address = f"{addr.street}, {addr.postal_code} {addr.city}".strip(", ")
        except Exception:
            pass

    org_name = getattr(settings, "DESIGN_STUDIO_APP_NAME", "Organisation")
    if apps.is_installed("site_kit"):
        try:
            from site_kit.models import SiteConfig
            org_name = SiteConfig.get_solo().site_name or org_name
        except Exception:
            pass

    from django.template.loader import render_to_string
    try:
        from design_studio.branding import get_branding_context, pdf_link_callback
        branding_ctx = get_branding_context("pdf")
    except Exception:
        branding_ctx = None
        pdf_link_callback = None

    from design_studio.permissions import is_npo_profile
    from design_studio.pdf import render_pdf_response

    return render_pdf_response(
        "cal_kit/event_credit_note_pdf.html",
        {
            "event": ev,
            "summary": summary,
            "org_name": org_name,
            "branding": branding_ctx,
            "instructor_address": instructor_address,
            "instructor_tax_id": instructor_tax_id,
            "credit_note_no": f"GS-{ev.start_at:%Y}-{ev.id:04d}",
            "issued_date": timezone.localdate(),
            "is_npo_profile": is_npo_profile(),
        },
        filename=f"gutschrift-{ev.id}.pdf",
        request=request,
    )


@login_required
@require_POST
def event_billing_to_finance_view(request, pk):
    ev = get_object_or_404(CalendarEvent.objects.select_related("offering_template"), pk=pk)
    if not apps.is_installed("finance_kit"):
        messages.warning(request, "finance_kit ist nicht installiert.")
        return redirect("cal_kit:event_billing", pk=ev.id)
    from finance_kit.models import LedgerEntry
    from finance_kit.services import next_doc_number
    from finance_kit.views import _has_finance_access

    if not _has_finance_access(request.user, write=True):
        return HttpResponse("Kein Zugriff auf Finanzen.", status=403)

    summary = get_event_billing_summary(ev)
    created = 0
    d_str = timezone.localtime(ev.start_at).strftime("%d.%m.%Y") if ev.start_at else ""
    proj_ref = f"cal_event:{ev.id}"
    proj_lbl = f"{ev.title} ({d_str})"[:140] if d_str else ev.title[:140]

    pending_inc = summary["pending_income_to_book"]
    if pending_inc > 0:
        existing_inc_cnt = LedgerEntry.objects.filter(source_ref__startswith=f"cal_event:{ev.id}:income", is_cancelled=False).count()
        sref = f"cal_event:{ev.id}:income" if existing_inc_cnt == 0 else f"cal_event:{ev.id}:income:{existing_inc_cnt + 1}"
        desc_prefix = "Einnahmen" if existing_inc_cnt == 0 else "Nachzahlung Einnahmen"
        LedgerEntry.objects.create(
            source_ref=sref,
            project_ref=proj_ref,
            project_label=proj_lbl,
            date=timezone.localdate(),
            entry_type="income",
            sphere="zweckbetrieb",
            amount=pending_inc,
            description=f"{desc_prefix}: {ev.title}"[:220],
            category_name="Kurs- & Teilnahmegebühren",
            receipt_number=next_doc_number("BEL", LedgerEntry, "receipt_number"),
            created_by=request.user,
        )
        created += 1

    pending_hon = summary["pending_honorarium_to_book"]
    if pending_hon > 0:
        existing_hon_cnt = LedgerEntry.objects.filter(source_ref__startswith=f"cal_event:{ev.id}:honorarium", is_cancelled=False).count()
        sref = f"cal_event:{ev.id}:honorarium" if existing_hon_cnt == 0 else f"cal_event:{ev.id}:honorarium:{existing_hon_cnt + 1}"
        desc_prefix = "Honorar" if existing_hon_cnt == 0 else "Nachtrag Honorar"
        LedgerEntry.objects.create(
            source_ref=sref,
            project_ref=proj_ref,
            project_label=proj_lbl,
            date=timezone.localdate(),
            entry_type="expense",
            sphere="zweckbetrieb",
            amount=pending_hon,
            description=f"{desc_prefix}: {ev.title}"[:220],
            category_name="Dozenten-Honorar",
            receipt_number=next_doc_number("BEL", LedgerEntry, "receipt_number"),
            person_ref=ev.instructor_ref[:64],
            person_name=ev.instructor_name[:140],
            tax_exempt_paragraph="3_26" if request.POST.get("use_3_26") == "on" else "",
            created_by=request.user,
        )
        created += 1

    if created:
        messages.success(request, f"{created} Buchung(en) ins Finanzjournal übernommen.")
    else:
        messages.info(request, "Alle aktuellen Einnahmen & Honorare sind bereits im Finanzjournal verbucht.")
    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
@require_POST
def event_billing_add_cost_view(request, pk):
    """Create a GoBD-compliant LedgerEntry linked to this CalendarEvent directly from event_billing."""
    ev = get_object_or_404(CalendarEvent, pk=pk)
    if not apps.is_installed("finance_kit"):
        messages.warning(request, "finance_kit ist nicht installiert.")
        return redirect("cal_kit:event_billing", pk=ev.id)
    from finance_kit.models import LedgerEntry
    from finance_kit.services import next_doc_number
    from finance_kit.views import _has_finance_access

    if not _has_finance_access(request.user, write=True):
        return HttpResponse("Kein Zugriff auf Finanzen.", status=403)

    amt = parse_decimal_or_none(request.POST.get("amount"))
    if not amt or amt <= 0:
        messages.error(request, "Betrag muss größer als 0,00 € sein.")
        return redirect("cal_kit:event_billing", pk=ev.id)
    etype = request.POST.get("entry_type") if request.POST.get("entry_type") in ("income", "expense") else "expense"
    cat_name = (request.POST.get("category_name") or ("Zuschüsse & Fördermittel" if etype == "income" else "Material, Büro & Porto")).strip()[:80]
    desc = (request.POST.get("description") or f"{cat_name}: {ev.title}").strip()[:220]
    d_str = timezone.localtime(ev.start_at).strftime("%d.%m.%Y") if ev.start_at else ""
    LedgerEntry.objects.create(
        date=request.POST.get("date") or timezone.localdate(),
        entry_type=etype,
        sphere="zweckbetrieb",
        amount=amt,
        description=desc,
        category_name=cat_name,
        receipt_number=next_doc_number("BEL", LedgerEntry, "receipt_number"),
        receipt_file=request.FILES.get("receipt_file"),
        project_ref=f"cal_event:{ev.id}",
        project_label=(f"{ev.title} ({d_str})" if d_str else ev.title)[:140],
        created_by=request.user,
    )
    messages.success(request, "Buchung im Finanzjournal erfasst und dem Termin zugeordnet.")
    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
@require_POST
def event_billing_override_view(request, pk):
    """Save optional per-event honorarium_mode / honorarium_amount / min_participants override."""
    ev = get_object_or_404(CalendarEvent, pk=pk)
    can_manage = _has_billing_manage_access(request.user) or ev.user_id == request.user.id
    if not can_manage:
        return HttpResponse("Kein Zugriff.", status=403)
    hmode = (request.POST.get("honorarium_mode") or "").strip()
    if hmode == "" or hmode in dict(HONORARIUM_MODE_CHOICES):
        ev.honorarium_mode = hmode
    ev.honorarium_amount = parse_decimal_or_none(request.POST.get("honorarium_amount"))
    raw_min = (request.POST.get("min_participants") or "").strip()
    ev.min_participants = int(raw_min) if raw_min.isdigit() and int(raw_min) > 0 else None
    ev.save(update_fields=["honorarium_mode", "honorarium_amount", "min_participants"])
    messages.success(request, "Termin-Kalkulation aktualisiert.")
    return redirect("cal_kit:event_billing", pk=ev.id)


@login_required
def recap_manage_view(request, pk, target_type="event"):
    """Nachlese / Foto-Album für einen Termin oder eine Kursvorlage verwalten (Mehrfach-Upload + Vorschau)."""
    if not apps.is_installed("list_kit"):
        messages.warning(request, "list_kit ist nicht installiert — Nachlese-Alben sind nicht verfügbar.")
        return redirect("cal_kit:calendar")

    from list_kit.models import Collection, Entry, EntryImage
    from list_kit.services import get_gallery_collections_for_recap, get_or_create_recap_collection

    if target_type == "program":
        obj = get_object_or_404(Program, pk=pk)
        back_url = reverse("cal_kit:program_list")
        back_label = "Programme"
        default_title = f"Nachlese: {obj.title}"[:250]
        event_date = None
    elif target_type == "offering":
        obj = get_object_or_404(OfferingTemplate, pk=pk)
        back_url = reverse("cal_kit:offering_list") + f"#offering-{obj.id}"
        back_label = "Kursvorlagen"
        default_title = f"Nachlese: {obj.title}"[:250]
        event_date = None
    else:
        obj = get_object_or_404(CalendarEvent, pk=pk)
        back_url = reverse("cal_kit:event_billing", args=[obj.id])
        back_label = "Termin & Abrechnung"
        d_str = timezone.localtime(obj.start_at).strftime("%d.%m.%Y") if obj.start_at else ""
        default_title = (f"Nachlese: {obj.title} ({d_str})" if d_str else f"Nachlese: {obj.title}")[:250]
        event_date = obj.start_at

    can_manage = _has_billing_manage_access(request.user) or getattr(obj, "user_id", None) == request.user.id
    if not can_manage:
        return HttpResponse("Kein Zugriff.", status=403)

    default_col, _ = get_or_create_recap_collection(request.user)
    gallery_collections = get_gallery_collections_for_recap()
    if not any(c.id == default_col.id for c in gallery_collections):
        gallery_collections.insert(0, default_col)

    recap_entry = None
    if obj.recap_entry_id:
        recap_entry = (
            Entry.objects.select_related("collection", "cover_media_asset")
            .prefetch_related("images__media_asset")
            .filter(pk=obj.recap_entry_id)
            .first()
        )

    if request.method == "POST":
        action = (request.POST.get("action") or "save_album").strip()

        if action == "remove_image" and recap_entry:
            img_id = request.POST.get("image_id")
            if img_id and str(img_id).isdigit():
                img_obj = recap_entry.images.filter(pk=int(img_id)).first()
                if img_obj:
                    was_cover = recap_entry.cover_media_asset_id and img_obj.media_asset_id == recap_entry.cover_media_asset_id
                    img_obj.delete()
                    if was_cover:
                        nxt = recap_entry.images.exclude(media_asset_id__isnull=True).first()
                        recap_entry.cover_media_asset_id = nxt.media_asset_id if nxt else None
                        recap_entry.save(update_fields=["cover_media_asset"])
                    messages.success(request, "Bild aus der Nachlese entfernt.")
            return redirect(request.path)

        if action == "set_cover" and recap_entry:
            asset_id = (request.POST.get("media_asset_id") or "").strip()
            if asset_id:
                try:
                    from design_studio.models import MediaAsset
                    ma = MediaAsset.objects.filter(pk=asset_id).first()
                    if ma:
                        recap_entry.cover_media_asset = ma
                        recap_entry.save(update_fields=["cover_media_asset"])
                        messages.success(request, "Titelbild aktualisiert.")
                except Exception:
                    pass
            return redirect(request.path)

        # Default action: save_album (create or update album + attach uploaded MediaAsset IDs)
        album_title = (request.POST.get("album_title") or default_title).strip()[:255] or default_title
        album_notes = (request.POST.get("album_notes") or "").strip()
        visibility = (request.POST.get("visibility") or "public").strip()
        if visibility not in ("public", "internal", "draft"):
            visibility = "public"
        target_col_id = (request.POST.get("collection_id") or "").strip()
        target_col = default_col
        if target_col_id:
            found_col = Collection.objects.filter(pk=target_col_id).first()
            if found_col:
                target_col = found_col

        if recap_entry is None:
            recap_entry = Entry.objects.create(
                collection=target_col,
                title=album_title,
                notes=album_notes,
                visibility=visibility,
                start_date=event_date,
                created_by=request.user,
            )
            obj.recap_entry_id = recap_entry.id
            obj.save(update_fields=["recap_entry_id"])
        else:
            recap_entry.title = album_title
            recap_entry.notes = album_notes
            recap_entry.visibility = visibility
            if target_col.id != recap_entry.collection_id:
                recap_entry.collection = target_col
            if event_date and not recap_entry.start_date:
                recap_entry.start_date = event_date
            recap_entry.save()

        asset_ids = [aid.strip() for aid in request.POST.getlist("media_asset_ids") if aid and aid.strip()]
        captions = request.POST.getlist("media_captions")
        cover_asset_id = (request.POST.get("cover_asset_id") or "").strip()
        added = 0
        if asset_ids:
            from design_studio.models import MediaAsset
            existing_mids = set(
                str(mid) for mid in recap_entry.images.exclude(media_asset_id__isnull=True).values_list("media_asset_id", flat=True)
            )
            assets_map = {str(a.id): a for a in MediaAsset.objects.filter(pk__in=asset_ids)}
            first_added_asset = None
            for idx, aid in enumerate(asset_ids):
                ma = assets_map.get(aid)
                if not ma:
                    continue
                if first_added_asset is None:
                    first_added_asset = ma
                if aid in existing_mids:
                    continue
                cap = (captions[idx] if idx < len(captions) else "").strip()[:200]
                EntryImage.objects.create(
                    entry=recap_entry,
                    media_asset=ma,
                    caption=cap,
                )
                existing_mids.add(aid)
                added += 1

            if cover_asset_id and cover_asset_id in assets_map:
                recap_entry.cover_media_asset = assets_map[cover_asset_id]
                recap_entry.save(update_fields=["cover_media_asset"])
            elif not recap_entry.cover_media_asset_id and first_added_asset:
                recap_entry.cover_media_asset = first_added_asset
                recap_entry.save(update_fields=["cover_media_asset"])

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({
                "ok": True,
                "added": added,
                "entry_id": recap_entry.id,
                "redirect_url": request.path,
            })
        messages.success(request, f"Nachlese-Album gespeichert ({added} neue Fotos hinzugefügt).")
        return redirect(request.path)

    existing_images = list(recap_entry.images.select_related("media_asset").all()) if recap_entry else []
    public_album_url = ""
    if recap_entry and recap_entry.visibility == "public":
        try:
            public_album_url = reverse("site_kit:collection_entry_detail", args=[recap_entry.id])
        except Exception:
            public_album_url = ""

    child_recaps = []
    if target_type == "program":
        child_eids = set(
            OfferingTemplate.objects.filter(program=obj, recap_entry_id__isnull=False)
            .values_list("recap_entry_id", flat=True)
        )
        child_eids.update(
            CalendarEvent.objects.filter(offering_template__program=obj, recap_entry_id__isnull=False)
            .values_list("recap_entry_id", flat=True)
        )
        if obj.recap_entry_id:
            child_eids.discard(obj.recap_entry_id)
        if child_eids:
            for ce in Entry.objects.filter(pk__in=child_eids).prefetch_related("images").order_by("-created_at"):
                child_recaps.append({
                    "id": ce.id,
                    "title": ce.title,
                    "visibility": ce.get_visibility_display(),
                    "photo_count": ce.images.count(),
                    "collection_id": ce.collection_id,
                })

    return render(request, "cal_kit/event_recap.html", {
        "active_tab": "programs" if target_type == "program" else ("offerings" if target_type == "offering" else "billing"),
        "target_type": target_type,
        "target_obj": obj,
        "back_url": back_url,
        "back_label": back_label,
        "recap_entry": recap_entry,
        "existing_images": existing_images,
        "child_recaps": child_recaps,
        "default_title": default_title,
        "default_col": default_col,
        "gallery_collections": gallery_collections,
        "public_album_url": public_album_url,
    })
