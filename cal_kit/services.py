from decimal import Decimal, InvalidOperation, ROUND_CEILING
import math

from django.apps import apps
from django.utils import timezone


def get_cal_profile_labels() -> dict:
    """Return industry-profile-specific terminology for cal_kit tabs and menus."""
    from django.conf import settings as dj_settings

    profile = (getattr(dj_settings, "CAL_KIT_BUSINESS_PROFILE", "") or getattr(dj_settings, "DOMAIN_KIT_BUSINESS_PROFILE", "") or "").strip().lower()
    if not profile and apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import DomainModuleSettings
            profile = (getattr(DomainModuleSettings.get_solo(), "business_profile", "") or "").strip().lower()
        except Exception:
            profile = ""

    if profile in ("verein", "club", "academy", "association", "kunstverein"):
        return {
            "profile": profile,
            "menu_label": "Kalender & Kurse",
            "calendar_tab": "Kalender",
            "offerings_tab": "Kursvorlagen",
            "offering_singular": "Kursvorlage",
            "offering_plural": "Kursvorlagen",
            "billing_tab": "Kurstermine & Abrechnung",
            "instructor_label": "Dozent / Leitung",
            "responsible_label": "Ansprechpartner (z. B. Kunstbeirat)",
            "program_title": "Jahresprogramm",
            "fee_label": "Kursgebühr",
        }
    if profile in ("practice", "praxis", "health", "medical", "therapy"):
        return {
            "profile": profile,
            "menu_label": "Kalender & Leistungen",
            "calendar_tab": "Kalender",
            "offerings_tab": "Leistungsvorlagen",
            "offering_singular": "Leistungsvorlage",
            "offering_plural": "Leistungsvorlagen",
            "billing_tab": "Termine & Abrechnung",
            "instructor_label": "Therapeut / Leitung",
            "responsible_label": "Praxisleitung / Ansprechpartner",
            "program_title": "Leistungsprogramm",
            "fee_label": "Gebühr / Preis",
        }
    return {
        "profile": profile or "default",
        "menu_label": "Kalender & Angebote",
        "calendar_tab": "Kalender",
        "offerings_tab": "Angebots-Vorlagen",
        "offering_singular": "Angebots-Vorlage",
        "offering_plural": "Angebots-Vorlagen",
        "billing_tab": "Termine & Abrechnung",
        "instructor_label": "Leitung / Durchführender",
        "responsible_label": "Zuständiger / Ansprechpartner",
        "program_title": "Programm & Angebote",
        "fee_label": "Preis / Gebühr",
    }


def get_contract_options() -> list[dict]:
    if not apps.is_installed("domain_kit"):
        return []
    try:
        from domain_kit.models import AssetItem
        items = []
        for c in AssetItem.objects.filter(asset_type="contract").select_related("person").order_by("title")[:200]:
            p_name = c.person.full_name if c.person else ""
            qty = f"{c.quantity} €" if c.quantity else ""
            meta = " · ".join(x for x in (p_name, qty, c.billing_interval) if x)
            items.append({
                "ref": f"contract:{c.id}",
                "label": f"{c.title} ({meta})" if meta else c.title,
                "person_ref": f"person:{c.person_id}" if c.person_id else "",
                "quantity": str(c.quantity) if c.quantity is not None else "",
            })
        return items
    except Exception:
        return []


def parse_decimal_or_none(raw):
    s = (str(raw or "").strip()).replace(",", ".")
    if not s:
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def resolve_person_name(ref: str) -> str:
    if ref and ref.startswith("person:") and apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import Person
            pid = int(ref.split(":", 1)[1])
            p = Person.objects.filter(pk=pid).first()
            return p.full_name if p else ""
        except Exception:
            return ""
    return ""


def round_up_5(val: Decimal) -> Decimal:
    """Round a positive Decimal up to the next multiple of 5 €."""
    if not val or val <= Decimal("0.00"):
        return Decimal("0.00")
    return (val / Decimal("5")).to_integral_value(rounding=ROUND_CEILING) * Decimal("5.00")


def _resolve_event_session_metrics(event) -> tuple[int, int, Decimal]:
    """Return (total_sessions, active_sessions, active_hours) for an event."""
    from datetime import timedelta
    if not getattr(event, "start_at", None):
        return 1, 1, Decimal("0.00")
    end_at = getattr(event, "end_at", None) or (event.start_at + timedelta(hours=1))
    dur_sec = max(0, int((end_at - event.start_at).total_seconds()))
    single_hours = (Decimal(dur_sec) / Decimal("3600")).quantize(Decimal("0.01"))
    if event.recurrence_rule in ("", "none"):
        return 1, 1, single_hours
    win_s = event.start_at - timedelta(days=1)
    win_e = event.start_at + timedelta(days=730)
    try:
        active_occ = list(event.get_occurrences(win_s, win_e, max_count=120))
        cancelled_cnt = event.exceptions.filter(cancelled=True).count()
    except Exception:
        active_occ = [(event.start_at, end_at, event.title)]
        cancelled_cnt = 0
    active_sessions = max(0, len(active_occ))
    total_sessions = active_sessions + cancelled_cnt
    total_sec = sum(max(0, int((e - s).total_seconds())) for s, e, _t in active_occ)
    active_hours = (Decimal(total_sec) / Decimal("3600")).quantize(Decimal("0.01"))
    return max(1, total_sessions), active_sessions, active_hours


def _resolve_entry_fee(entry, default_fee: Decimal, fee_non_member: Decimal | None, fee_reduced: Decimal | None) -> Decimal:
    """Resolve the actual tariff fee for a registration entry."""
    data = entry.custom_data_json or {}
    for k in ("fee_amount", "tariff_amount", "gebuehr", "preis"):
        raw = data.get(k)
        if raw not in (None, ""):
            try:
                val = Decimal(str(raw).replace(",", "."))
                if val >= Decimal("0.00"):
                    return val
            except Exception:
                pass
    tariff = str(data.get("tariff") or data.get("tarif") or data.get("preisgruppe") or "").strip().lower()
    if tariff in ("non_member", "nichtmitglied", "vollzahler", "gast", "extern") and fee_non_member is not None:
        return fee_non_member
    if tariff in ("reduced", "ermaessigt", "ermäßigt", "schueler", "schüler", "student", "kind") and fee_reduced is not None:
        return fee_reduced
    return default_fee


def get_event_billing_summary(event) -> dict:
    entries = []
    collection = None
    if apps.is_installed("list_kit"):
        try:
            from list_kit.models import Entry
            qs = (
                Entry.objects.filter(
                    collection__template__slug="kurs-anmeldung",
                    custom_data_json__event_id=str(event.id),
                )
                .select_related("collection")
                .order_by("created_at", "id")
            )
            entries = list(qs)
            if entries:
                collection = entries[0].collection
        except Exception:
            entries = []

    booked = [e for e in entries if (e.status or "").strip().lower() not in ("abgesagt", "abgelehnt", "cancelled", "warteliste", "waitlist")]
    waitlisted = [e for e in entries if (e.status or "").strip().lower() in ("warteliste", "waitlist")]
    for idx, wl_e in enumerate(waitlisted, start=1):
        wl_d = wl_e.custom_data_json or {}
        wl_e.waitlist_position = idx
        wl_e.waitlist_name = (wl_d.get("absender_name") or wl_d.get("name") or wl_e.title or "").strip()
        wl_e.waitlist_email = (wl_d.get("absender_email") or wl_d.get("email") or "").strip()
    free_slots = max(0, event.max_participants - len(booked)) if event.max_participants else None
    next_waitlisted = waitlisted[0] if (waitlisted and (free_slots is None or free_slots > 0)) else None
    paid = [e for e in booked if bool((e.custom_data_json or {}).get("is_paid"))]
    unpaid = [e for e in booked if not bool((e.custom_data_json or {}).get("is_paid"))]
    attended = [e for e in booked if (e.status or "").strip().lower() in ("teilgenommen", "attended")]
    cancelled = [e for e in entries if (e.status or "").strip().lower() in ("abgesagt", "abgelehnt", "cancelled")]

    tpl = getattr(event, "offering_template", None)
    fee = event.fee_amount if event.fee_amount is not None else (tpl.fee_amount if tpl and tpl.fee_amount is not None else Decimal("0.00"))
    fee_non_member = tpl.fee_non_member if tpl and tpl.fee_non_member is not None else None
    fee_reduced = tpl.fee_reduced if tpl and tpl.fee_reduced is not None else None
    min_participants = event.min_participants if event.min_participants is not None else (tpl.min_participants if tpl else None)
    estimated_extra_costs = (tpl.estimated_extra_costs if tpl and tpl.estimated_extra_costs is not None else Decimal("0.00"))

    # Honorarium mode & base rate
    honorarium_mode = (getattr(event, "honorarium_mode", "") or (tpl.honorarium_mode if tpl else "") or "flat").strip()
    honorarium_rate = Decimal("0.00")
    if getattr(event, "honorarium_amount", None) is not None:
        honorarium_rate = event.honorarium_amount
    elif tpl and tpl.honorarium_amount is not None:
        honorarium_rate = tpl.honorarium_amount
    elif event.contract_ref and event.contract_ref.startswith("contract:") and apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import AssetItem
            cid = int(event.contract_ref.split(":", 1)[1])
            c_obj = AssetItem.objects.filter(pk=cid).first()
            if c_obj and c_obj.quantity:
                honorarium_rate = c_obj.quantity
        except Exception:
            pass

    total_sessions, active_sessions, active_hours = _resolve_event_session_metrics(event)
    if honorarium_mode == "per_session":
        honorarium = (honorarium_rate * Decimal(active_sessions)).quantize(Decimal("0.01"))
        honorarium_formula = f"{active_sessions} × {honorarium_rate:.2f} € (pro Termin)"
    elif honorarium_mode == "per_hour":
        honorarium = (honorarium_rate * active_hours).quantize(Decimal("0.01"))
        honorarium_formula = f"{active_hours} Std. × {honorarium_rate:.2f} €"
    elif honorarium_mode == "per_participant":
        honorarium = (honorarium_rate * Decimal(len(booked))).quantize(Decimal("0.01"))
        honorarium_formula = f"{len(booked)} TN × {honorarium_rate:.2f} €"
    else:
        honorarium = honorarium_rate.quantize(Decimal("0.01"))
        honorarium_formula = f"{honorarium_rate:.2f} € (Pauschal)" if honorarium_rate > 0 else "—"

    def _dec(val, fallback=Decimal("0.00")):
        if val in (None, ""):
            return fallback
        try:
            return Decimal(str(val).replace(",", "."))
        except Exception:
            return fallback

    expected_revenue = Decimal("0.00")
    paid_revenue = Decimal("0.00")
    for e in booked:
        data = e.custom_data_json or {}
        e_fee = _resolve_entry_fee(e, fee, fee_non_member, fee_reduced)
        expected_revenue += e_fee
        if data.get("paid_amount") not in (None, ""):
            paid_revenue += _dec(data.get("paid_amount"))
        elif data.get("is_paid"):
            paid_revenue += e_fee

    cancellation_revenue = Decimal("0.00")
    for e in cancelled:
        data = e.custom_data_json or {}
        cfee = _dec(data.get("cancellation_fee"))
        cancellation_revenue += cfee
        if data.get("paid_amount") not in (None, ""):
            paid_revenue += _dec(data.get("paid_amount"))
        elif data.get("is_paid") and cfee > 0:
            paid_revenue += cfee

    expected_revenue += cancellation_revenue
    open_revenue = max(Decimal("0.00"), expected_revenue - paid_revenue)

    # Linked ledger entries (extra costs, grants, subsidies) & already-booked totals
    linked_entries = []
    extra_expenses = Decimal("0.00")
    extra_income = Decimal("0.00")
    booked_income_total = Decimal("0.00")
    booked_honorarium_total = Decimal("0.00")
    allowance_info = None
    if apps.is_installed("finance_kit"):
        try:
            from finance_kit.models import LedgerEntry
            from finance_kit.services import get_allowance_monitor
            proj_ref = f"cal_event:{event.id}"
            all_ev_ledger = list(
                LedgerEntry.objects.filter(is_cancelled=False)
                .filter(project_ref=proj_ref)
                .order_by("-date", "-id")
            )
            src_prefix_inc = f"cal_event:{event.id}:income"
            src_prefix_hon = f"cal_event:{event.id}:honorarium"
            # Also find legacy auto-booked entries without project_ref
            auto_inc_qs = LedgerEntry.objects.filter(is_cancelled=False, source_ref__startswith=src_prefix_inc)
            auto_hon_qs = LedgerEntry.objects.filter(is_cancelled=False, source_ref__startswith=src_prefix_hon)
            booked_income_total = sum((x.amount for x in auto_inc_qs), Decimal("0.00"))
            booked_honorarium_total = sum((x.amount for x in auto_hon_qs), Decimal("0.00"))
            auto_ids = {x.id for x in auto_inc_qs} | {x.id for x in auto_hon_qs}
            for le in all_ev_ledger:
                if le.id in auto_ids:
                    continue
                linked_entries.append(le)
                if le.entry_type == "expense":
                    extra_expenses += le.amount or Decimal("0.00")
                else:
                    extra_income += le.amount or Decimal("0.00")
            if event.instructor_ref:
                ev_year = event.start_at.year if event.start_at else timezone.localdate().year
                for a in get_allowance_monitor(year=ev_year):
                    if a.get("person_ref") == event.instructor_ref and a.get("paragraph", "").startswith("§ 3 Nr. 26 EStG"):
                        allowance_info = a
                        break
        except Exception:
            pass

    effective_extra_costs = extra_expenses if extra_expenses > 0 else estimated_extra_costs
    total_costs = (honorarium + effective_extra_costs).quantize(Decimal("0.01"))
    net_costs_to_cover = max(Decimal("0.00"), total_costs - extra_income)
    planned_net_result = (expected_revenue + extra_income - total_costs).quantize(Decimal("0.01"))
    net_result = (paid_revenue + extra_income - total_costs).quantize(Decimal("0.01"))

    def _ceil_tn(amount: Decimal, unit_fee: Decimal | None) -> int | None:
        if not unit_fee or unit_fee <= Decimal("0.00"):
            return None
        if amount <= Decimal("0.00"):
            return 0
        return int(math.ceil(float(amount) / float(unit_fee)))

    # Break-even range across tariffs
    unit_variable = honorarium_rate if honorarium_mode == "per_participant" else Decimal("0.00")
    fixed_costs = max(Decimal("0.00"), (Decimal("0.00") if honorarium_mode == "per_participant" else honorarium) + effective_extra_costs - extra_income)
    break_even_standard = _ceil_tn(fixed_costs, fee - unit_variable)
    break_even_non_member = _ceil_tn(fixed_costs, (fee_non_member - unit_variable) if fee_non_member is not None else None)
    break_even_reduced = _ceil_tn(fixed_costs, (fee_reduced - unit_variable) if fee_reduced is not None else None)
    be_candidates = [x for x in (break_even_standard, break_even_non_member, break_even_reduced) if x is not None]
    break_even_min = min(be_candidates) if be_candidates else None
    break_even_max = max(be_candidates) if be_candidates else None

    remaining_to_break_even = max(Decimal("0.00"), total_costs - extra_income - expected_revenue).quantize(Decimal("0.01"))
    needed_standard = _ceil_tn(remaining_to_break_even, fee - unit_variable)
    needed_non_member = _ceil_tn(remaining_to_break_even, (fee_non_member - unit_variable) if fee_non_member is not None else None)

    min_tn_result = None
    suggested_fee_breakeven = None
    suggested_fee_buffer = None
    if min_participants and min_participants > 0:
        min_rev = fee * Decimal(min_participants)
        min_cost = (honorarium_rate * Decimal(min_participants) if honorarium_mode == "per_participant" else honorarium) + effective_extra_costs
        min_tn_result = (min_rev + extra_income - min_cost).quantize(Decimal("0.01"))
        raw_per_tn = (net_costs_to_cover / Decimal(min_participants)) if honorarium_mode != "per_participant" else (unit_variable + (effective_extra_costs / Decimal(min_participants)))
        suggested_fee_breakeven = round_up_5(raw_per_tn)
        suggested_fee_buffer = round_up_5(raw_per_tn * Decimal("1.15"))

    pending_income_to_book = max(Decimal("0.00"), paid_revenue - booked_income_total).quantize(Decimal("0.01"))
    pending_honorarium_to_book = max(Decimal("0.00"), honorarium - booked_honorarium_total).quantize(Decimal("0.01"))

    return {
        "entries": entries,
        "collection": collection,
        "booked_count": len(booked),
        "paid_count": len(paid),
        "unpaid_count": len(unpaid),
        "attended_count": len(attended),
        "cancelled_count": len(cancelled),
        "waitlisted": waitlisted,
        "waitlist_count": len(waitlisted),
        "free_slots": free_slots,
        "next_waitlisted": next_waitlisted,
        "min_participants": min_participants,
        "fee_per_person": fee,
        "fee_non_member": fee_non_member,
        "fee_reduced": fee_reduced,
        "expected_revenue": expected_revenue.quantize(Decimal("0.01")),
        "paid_revenue": paid_revenue.quantize(Decimal("0.01")),
        "open_revenue": open_revenue.quantize(Decimal("0.01")),
        "honorarium_mode": honorarium_mode,
        "honorarium_rate": honorarium_rate,
        "honorarium_formula": honorarium_formula,
        "honorarium": honorarium,
        "estimated_extra_costs": estimated_extra_costs,
        "extra_expenses": extra_expenses.quantize(Decimal("0.01")),
        "extra_income": extra_income.quantize(Decimal("0.01")),
        "effective_extra_costs": effective_extra_costs.quantize(Decimal("0.01")),
        "linked_entries": linked_entries,
        "total_costs": total_costs,
        "planned_net_result": planned_net_result,
        "net_result": net_result,
        "break_even_standard": break_even_standard,
        "break_even_min": break_even_min,
        "break_even_max": break_even_max,
        "remaining_to_break_even": remaining_to_break_even,
        "needed_standard": needed_standard,
        "needed_non_member": needed_non_member,
        "min_tn_result": min_tn_result,
        "suggested_fee_breakeven": suggested_fee_breakeven,
        "suggested_fee_buffer": suggested_fee_buffer,
        "booked_income_total": booked_income_total.quantize(Decimal("0.01")),
        "pending_income_to_book": pending_income_to_book,
        "booked_honorarium_total": booked_honorarium_total.quantize(Decimal("0.01")),
        "pending_honorarium_to_book": pending_honorarium_to_book,
        "allowance_info": allowance_info,
    }


def get_program_billing_summary(program) -> dict:
    """Aggregate billing & linked finance entries across all events of a Program."""
    from .models import CalendarEvent
    events = list(
        CalendarEvent.objects.filter(offering_template__program=program)
        .select_related("offering_template")
        .order_by("start_at")
    )
    total_expected = Decimal("0.00")
    total_paid = Decimal("0.00")
    total_honorarium = Decimal("0.00")
    total_extra_expenses = Decimal("0.00")
    total_extra_income = Decimal("0.00")
    total_booked = 0
    for ev in events:
        s = get_event_billing_summary(ev)
        total_expected += s["expected_revenue"]
        total_paid += s["paid_revenue"]
        total_honorarium += s["honorarium"]
        total_extra_expenses += s["extra_expenses"]
        total_extra_income += s["extra_income"]
        total_booked += s["booked_count"]

    # Direct program-level LedgerEntry bookings (project_ref=cal_program:<id>)
    if apps.is_installed("finance_kit"):
        try:
            from finance_kit.models import LedgerEntry
            for le in LedgerEntry.objects.filter(is_cancelled=False, project_ref=f"cal_program:{program.id}"):
                if le.entry_type == "expense":
                    total_extra_expenses += le.amount or Decimal("0.00")
                else:
                    total_extra_income += le.amount or Decimal("0.00")
        except Exception:
            pass

    total_costs = (total_honorarium + total_extra_expenses).quantize(Decimal("0.01"))
    planned_net = (total_expected + total_extra_income - total_costs).quantize(Decimal("0.01"))
    actual_net = (total_paid + total_extra_income - total_costs).quantize(Decimal("0.01"))
    budget = getattr(program, "budget_amount", None) or Decimal("0.00")
    budget_pct = min(999, int((total_costs / budget) * 100)) if budget > 0 else 0
    return {
        "program": program,
        "event_count": len(events),
        "booked_count": total_booked,
        "expected_revenue": total_expected.quantize(Decimal("0.01")),
        "paid_revenue": total_paid.quantize(Decimal("0.01")),
        "honorarium": total_honorarium.quantize(Decimal("0.01")),
        "extra_expenses": total_extra_expenses.quantize(Decimal("0.01")),
        "extra_income": total_extra_income.quantize(Decimal("0.01")),
        "total_costs": total_costs,
        "planned_net": planned_net,
        "actual_net": actual_net,
        "budget": budget,
        "budget_pct": budget_pct,
        "budget_status": "danger" if (budget > 0 and total_costs > budget) else ("warning" if budget_pct >= 80 else "ok"),
    }


def _event_active_occurrences_count(ev) -> int:
    """Count remaining non-cancelled occurrences of a CalendarEvent."""
    from datetime import timedelta
    if not ev.is_recurring:
        return 0 if ev.exceptions.filter(cancelled=True).exists() else 1
    win_s = ev.start_at - timedelta(days=1)
    win_e = ev.start_at + timedelta(days=730)
    if ev.recurrence_until:
        from datetime import datetime as _dt
        u_dt = _dt.combine(ev.recurrence_until, _dt.max.time())
        if ev.start_at.tzinfo:
            u_dt = u_dt.replace(tzinfo=ev.start_at.tzinfo)
        if u_dt + timedelta(days=1) > win_e:
            win_e = u_dt + timedelta(days=1)
    return sum(1 for _ in ev.get_occurrences(win_s, win_e))


def check_course_consistency() -> dict:
    """Bidirectional consistency check between OfferingTemplate and CalendarEvent."""
    from .models import CalendarEvent, OfferingTemplate

    ghost_events = []
    hidden_or_closed_events = []
    unscheduled_offerings = []
    unlinked_matching_events = []
    unlinked_reg_events = []

    offerings = list(
        OfferingTemplate.objects.filter(is_active=True)
        .select_related("program", "category")
        .prefetch_related("events__exceptions")
        .order_by("position", "title")
    )
    tpl_by_title = {}
    for tpl in offerings:
        key = (tpl.title or "").strip().lower()
        if key and key not in tpl_by_title:
            tpl_by_title[key] = tpl
        evs = list(tpl.events.all())
        if tpl.show_in_program and not evs:
            unscheduled_offerings.append(tpl)
        for ev in evs:
            occ_cnt = _event_active_occurrences_count(ev)
            if occ_cnt == 0:
                ghost_events.append(ev)
            elif tpl.show_in_program and (not ev.is_public or not ev.allow_registration):
                hidden_or_closed_events.append(ev)

    orphan_evs = (
        CalendarEvent.objects.filter(offering_template__isnull=True)
        .prefetch_related("exceptions")
        .order_by("start_at", "id")
    )
    for ev in orphan_evs:
        if _event_active_occurrences_count(ev) == 0:
            continue
        t_key = (ev.title or "").strip().lower()
        matched_tpl = tpl_by_title.get(t_key)
        if matched_tpl:
            unlinked_matching_events.append({"event": ev, "template": matched_tpl})
        elif ev.allow_registration:
            unlinked_reg_events.append(ev)

    fixable_count = len(ghost_events) + len(hidden_or_closed_events) + len(unlinked_matching_events)
    total_issues = fixable_count + len(unscheduled_offerings) + len(unlinked_reg_events)
    return {
        "ghost_events": ghost_events,
        "hidden_or_closed_events": hidden_or_closed_events,
        "unscheduled_offerings": unscheduled_offerings,
        "unlinked_matching_events": unlinked_matching_events,
        "unlinked_reg_events": unlinked_reg_events,
        "fixable_count": fixable_count,
        "total_issues": total_issues,
    }


def fix_course_consistency(fix_type: str = "all", target_id: int | None = None, template_id: int | None = None) -> dict:
    """Repair detected consistency gaps between OfferingTemplate and CalendarEvent."""
    from .models import CalendarEvent, OfferingTemplate

    deleted_ghosts = 0
    published_events = 0
    linked_events = 0

    if fix_type in ("all", "ghost"):
        report = check_course_consistency()
        for ev in report["ghost_events"]:
            if target_id and ev.id != target_id:
                continue
            ev.delete()
            deleted_ghosts += 1

    if fix_type in ("all", "visibility"):
        report = check_course_consistency()
        for ev in report["hidden_or_closed_events"]:
            if target_id and ev.id != target_id:
                continue
            ev.is_public = True
            ev.allow_registration = True
            ev.save(update_fields=["is_public", "allow_registration"])
            published_events += 1

    if fix_type in ("all", "link"):
        if fix_type == "link" and target_id and template_id:
            ev = CalendarEvent.objects.filter(pk=target_id, offering_template__isnull=True).first()
            tpl = OfferingTemplate.objects.filter(pk=template_id).first()
            if ev and tpl:
                ev.offering_template = tpl
                ev.save(update_fields=["offering_template"])
                linked_events += 1
        else:
            report = check_course_consistency()
            for item in report["unlinked_matching_events"]:
                ev = item["event"]
                tpl = item["template"]
                if target_id and ev.id != target_id:
                    continue
                ev.offering_template = tpl
                ev.save(update_fields=["offering_template"])
                linked_events += 1

    return {
        "deleted_ghosts": deleted_ghosts,
        "published_events": published_events,
        "linked_events": linked_events,
    }
