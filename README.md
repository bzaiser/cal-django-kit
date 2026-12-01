# cal-django-kit

Wiederverwendbares Kalender-, Kurs- und Veranstaltungs-Kit (FullCalendar Offline-Bundle, Design-Studio-Theme-kompatibel) für Django + `django-design-studio`.

## Kernfunktionen

- **Branchenprofil-abhängige Navigation**:
  - Dynamische Tabs je nach Profil (z. B. `kunstverein`: **Kalender | Kursvorlagen | Kurstermine & Abrechnung**).
- **Kalender-Ansichten & Serientermine**:
  - Jahr, Monat, Woche, Tag & Liste mit Drag & Drop, Resize, Smart-Auto-Icons (`Ohne` optional) & Hover-Card.
  - Serientermine (`daily`, `weekly`, `monthly`, `yearly`, `repeat_count`, `recurrence_until`, `BYDAY`) sowie freie Einzeltermine (`custom_dates`) und Einzel-Ausnahmen (`CalendarEventException`).
  - Kalender-Kategorien (`CalendarCategory`) mit Farbe, Icon und Filter-Chips.
- **Kursvorlagen & Programme (`OfferingTemplate`, `Program`)**:
  - Wiederverwendbare Kurs-/Veranstaltungsvorlagen mit Bild, Prosa-Beschreibung, gestaffelten Preisen (z. B. Mitglied / Gast), Dozent & Ansprechpartner (aus `domain_kit.Person`) sowie Vertrags-/Honorar-Zuordnung.
  - Ein-Klick-Erstellung konkreter Termine oder Terminserien aus einer Vorlage.
- **Visuelle Click-to-Edit Editoren (`event_editor.html`, `offering_editor.html`)**:
  - Einheitliche 3-Zonen-Bearbeitung über `DSClickToEdit`: Live-Karte direkt bearbeiten (Titel, Teaser, Beschreibung, Bild-Slot mit Upload/Mediathek), Meta-Panel für Zeiten, Ort, Preise, Kapazität, Veröffentlichung & Sichtbarkeit.
- **Teilnehmer- & Honorar-Abrechnung**:
  - Pro Termin unter `/calendar/events/<id>/billing/`: Teilnehmerstatus, Zahlungsstatus, Honorar-/Einnahmen-Übersicht, CSV-Export und Gutschrift-/Abrechnungs-PDF.
- **Erinnerungen, iCalendar & CalDAV**:
  - Vorab-Alarme (`VALARM`), Management-Command `cal_send_reminders` (optional über `notify_kit`).
  - `/calendar/feed.ics` mit `RRULE`, `BYDAY`, `EXDATE`, `VALARM` sowie CalDAV-PUT-Helper.

## Wichtige URLs

- `/calendar/` – Hauptkalender mit Filter-Chips
- `/calendar/offerings/` – Kursvorlagen & Programme
- `/calendar/offerings/<id>/edit/` – Visueller Vorlagen-Editor
- `/calendar/events/<id>/edit/` – Visueller Termin-Editor
- `/calendar/events/<id>/billing/` – Termin- & Honorarabrechnung
- `/calendar/feed.ics` – iCalendar-Feed

## Einbindung

```python
# settings.py
INSTALLED_APPS = [..., "design_studio", "cal_kit"]

# urls.py (empfohlen über ops_kit.runtime, damit per UI de-/aktivierbar)
from ops_kit.runtime import optional_kit_path
urlpatterns += optional_kit_path("cal_kit", "calendar/", "cal_kit.urls")
```

## Tests

```bash
python tests/test_cal_kit.py
```
