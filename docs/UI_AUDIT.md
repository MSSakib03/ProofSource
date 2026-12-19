# UI design audit

Visual issues only (colour, size, shape, placement). Done in PR "UI design audit".

## Done
- Ghost buttons look ghost; the secondary-button rule no longer swallows ghost, outline and static buttons.
- One recipe each for: buttons (`ps-btn`, `-sm`, `-lg`), notices (`ps-callout`), toggles (`ps-seg`), pane tabs (`ps-pane-tab`), table headers (`ps-thead`), chips, dialogs (`ps-dialog`) and fields (`ps-input`, `ps-input-group`).
- Review decisions: equal size, "accept" is the one solid action, busy state visible.
- Status colours: needs-fix orange, upcoming sky, books neutral, one accent blue in dark mode.
- Charts scroll instead of overlapping; tab bars show a shadow when they scroll; the active tab line is no longer clipped.
- Dark mode: page background token, medals, borders.
- `tests/test_ui_design.py` keeps the shared recipes shared.

## Left as is
- The config "Status" and "Backup" tabs are separate cards under the header card.
