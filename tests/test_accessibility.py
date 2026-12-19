"""Accessibility and the unsaved-form warning: checked on the template source and its texts (no browser)."""
import json
import os
import re

from test_app import Base

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    return open(os.path.join(ROOT, *p), encoding="utf-8").read()


class AccessibilityTests(Base):
    def setUp(self):
        super().setUp()
        self.tpl = read("templates", "index.html")
        self.css = read("static", "src", "app.css")

    def test_every_dialog_takes_and_returns_focus(self):
        dialogs = re.findall(r'<div[^>]*role="dialog"[^>]*>', self.tpl)
        self.assertGreaterEqual(len(dialogs), 5)
        for d in dialogs:
            self.assertIn("v-dialog-focus", d)
        self.assertIn(".directive('dialogFocus'", self.tpl)
        self.assertIn("e.key !== 'Tab'", self.tpl)               # Tab stays inside
        self.assertIn("r.focus(", self.tpl)                      # focus returns on close

    def test_checkboxes_and_raw_inputs_show_keyboard_focus(self):
        self.assertIn("input[type=checkbox]:focus-visible", self.css)
        self.assertIn("select:not(.ps-input):focus-visible", self.css)

    def test_toggles_say_which_one_is_on(self):
        for needle in (':aria-pressed="juryScope', ':aria-pressed="selectMode"', ":aria-pressed=\"cform[pol[0]] === v\"",
                       ":aria-pressed=\"juryPaneTab === 'edit'\"", ':aria-selected="centralTab === tab"'):
            self.assertIn(needle, self.tpl)

    def test_menus_do_not_claim_a_role_they_do_not_keep(self):
        self.assertNotIn('role="menu"', self.tpl)
        self.assertNotIn('role="menuitem"', self.tpl)

    def test_messages_are_announced_from_permanent_regions(self):
        self.assertIn('<div class="sr-only" role="alert">', self.tpl)
        self.assertIn("@mouseenter=\"pauseNotice\"", self.tpl)

    def test_fields_get_names_for_screen_readers(self):
        self.assertIn("function linkFieldNames", self.tpl)
        self.assertIn("setAttribute('aria-label', name)", self.tpl)
        self.assertIn(":alt=\"juryPage.page_title\"", self.tpl)
        for k in ("zoomIn", "zoomOut"):
            self.assertIn(f"t('{k}')", self.tpl)

    def test_touch_targets_and_contrast_rules_exist(self):
        self.assertIn("@media (pointer: coarse)", self.css)
        self.assertIn("min-height: 2.25rem", self.css)
        self.assertIn("html:not(.dark) #ps-main .text-slate-400", self.css)

    def test_a_failed_list_load_is_not_shown_as_no_contests(self):
        self.assertIn("contestsError", self.tpl)
        self.assertIn("t('contestsLoadFailed')", self.tpl)

    def test_descriptions_open_from_the_keyboard(self):
        self.assertIn('role="button" tabindex="0" :aria-expanded="descOpen"', self.tpl)
        self.assertIn(':aria-expanded="centralDescOpen"', self.tpl)

    def test_texts_exist_in_both_languages(self):
        en, bn = json.loads(read("translations", "en.json")), json.loads(read("translations", "bn.json"))
        for k in ("zoomIn", "zoomOut", "contestsLoadFailed", "retry", "wikiTextChangedNotice", "discardTitle", "discardMsg"):
            self.assertTrue(en.get(k) and bn.get(k), k)


class LeaveWarningTests(Base):
    def setUp(self):
        super().setUp()
        self.tpl = read("templates", "index.html")

    def test_header_links_and_hero_buttons_ask_first(self):
        head = self.tpl[:self.tpl.index("</header>")]
        for h in ("goHome", "openCreateContest", "openCreateCentral", "openToolAdmins", "openTrash"):
            self.assertIn(f'guardLeave({h})', head)
            self.assertNotRegex(head, rf'@click(\.prevent)?="{h}"')
        hero = self.tpl[self.tpl.index("</header>"):self.tpl.index("</header>") + 12000]
        self.assertIn("guardLeave(openCreateContest)", hero)

    def test_closing_the_tab_is_guarded_and_the_central_form_is_tracked(self):
        self.assertIn("addEventListener('beforeunload'", self.tpl)
        self.assertIn("this._cformSnap = JSON.stringify(this.cform)", self.tpl)
        self.assertIn("hasUnsavedForm()", self.tpl)
