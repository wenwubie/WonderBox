"""心理测验：选自《越玩越成功：全世界成功者正在玩的500个心理测试》。

10 个章节分类、500 道测试题：单题选择与系列评分题（含跳转型测试）。
操作：
  K1 上一页 / K2 下一页（翻完当前题自动进入下一题）
  K3 显示答案；答案页再按 K3 退出答案，K1/K2 翻答案页
  长按 K3：答题中返回分类列表，分类列表中退出程序
"""

import importlib
import json
import os
import random
import re
import sys


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "psych_tests.json")
ROOT_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, ROOT_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "Lucky Wheel"))
wheel_support = importlib.import_module("lucky_wheel")
present_frame = wheel_support.present_frame
spi_lcd = wheel_support.spi_lcd

from common import audio as audio_output
from common import sfx as sfx_helper
from common import sound_settings
from common import ui_theme

import pygame


ORDER_KEY = "psych_order"
ORDER_SEQUENTIAL = "sequential"
ORDER_RANDOM = "random"
ORDER_LABELS = {ORDER_SEQUENTIAL: "顺序", ORDER_RANDOM: "随机"}

# 固定的暖色与浅色（与全局风格无关，保证在任意风格下可读）
CORAL = (224, 102, 91)
YELLOW = (255, 204, 93)
ANSWER_PILL = (216, 241, 230)
FOOTER_COLORS = ((248, 167, 146), (115, 199, 183), (255, 208, 112))
FOOTER_DISABLED = (218, 228, 222)
FOOTER_TEXT = (45, 55, 52)
FOOTER_DISABLED_TEXT = (126, 136, 132)

CHAPTER_COLORS = (
    (224, 102, 91), (74, 145, 135), (225, 165, 55), (140, 110, 180), (89, 143, 206),
    (87, 158, 120), (230, 129, 95), (196, 110, 150), (96, 128, 190), (115, 150, 90),
)


class GPIOButtons(wheel_support.GPIOButtons):
    """树莓派按键：K3 长按统一上报 HOLD_K3，由程序按当前界面决定含义。"""

    def poll(self):
        return ["HOLD_K3" if action == "QUIT" else action for action in super().poll()]


def load_order_preference():
    raw = sound_settings.read_raw()
    mode = raw.get(ORDER_KEY)
    return ORDER_RANDOM if mode == ORDER_RANDOM else ORDER_SEQUENTIAL


def save_order_preference(mode):
    mode = ORDER_RANDOM if mode == ORDER_RANDOM else ORDER_SEQUENTIAL
    return sound_settings.update({ORDER_KEY: mode})


def load_chapters(path=DATA_PATH):
    """读取并校验题库，返回章节列表。"""
    with open(path, encoding="utf-8") as source:
        data = json.load(source)
    chapters = data.get("chapters") if isinstance(data, dict) else None
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("题库格式错误：缺少章节列表")
    result = []
    for chapter in chapters:
        if not isinstance(chapter, dict):
            continue
        name, tests = chapter.get("name"), chapter.get("tests")
        if not isinstance(name, str) or not name.strip() or not isinstance(tests, list):
            continue
        clean_tests = []
        for test in tests:
            if not isinstance(test, dict):
                continue
            title, questions, answers = test.get("title"), test.get("questions"), test.get("answers")
            if not isinstance(title, str) or not title.strip():
                continue
            if not isinstance(questions, list) or not questions:
                continue
            if not isinstance(answers, list) or not answers:
                continue
            clean_questions = []
            valid = True
            for question in questions:
                if not isinstance(question, dict) or not isinstance(question.get("text"), str):
                    valid = False
                    break
                text = question["text"].strip()
                if not text:
                    valid = False
                    break
                options = []
                for option in question.get("options", []):
                    if (isinstance(option, dict) and isinstance(option.get("label"), str)
                            and isinstance(option.get("text"), str) and option["text"].strip()):
                        options.append({"label": option["label"].strip(), "text": option["text"].strip()})
                item = {"text": text, "options": options}
                if isinstance(question.get("number"), int):
                    item["number"] = question["number"]
                clean_questions.append(item)
            if not valid:
                continue
            clean_answers = [answer.strip() for answer in answers
                             if isinstance(answer, str) and answer.strip()]
            if not clean_answers:
                continue
            entry = {
                "id": test.get("id"),
                "title": title.strip(),
                "note": test.get("note", "").strip() if isinstance(test.get("note"), str) else "",
                "questions": clean_questions,
                "answers": clean_answers,
            }
            if len(clean_questions) > 1:
                entry["series"] = True
                entry["branch"] = bool(test.get("branch"))
                entry["hint"] = test.get("hint").strip() if isinstance(test.get("hint"), str) else ""
            clean_tests.append(entry)
        if clean_tests:
            result.append({
                "name": name.strip(),
                "title": chapter.get("title", "").strip() if isinstance(chapter.get("title"), str) else "",
                "description": chapter.get("description", "").strip()
                if isinstance(chapter.get("description"), str) else "",
                "tests": clean_tests,
            })
    if not result:
        raise ValueError("题库没有有效测试")
    return result


class PsychSession:
    """一次分类测试的浏览状态：题目顺序、当前题、当前页、答案模式。"""

    def __init__(self, chapter, randomize=False, rng=None, page_provider=None):
        self.chapter = chapter
        self.tests = chapter["tests"]
        if not self.tests:
            raise ValueError("分类没有题目")
        self.order = list(range(len(self.tests)))
        self.rng = rng if rng is not None else random.Random()
        if randomize:
            self.rng.shuffle(self.order)
        self.page_provider = page_provider if page_provider is not None else (lambda test: (1, 1))
        self.position = 0
        self.page = 0
        self.answer_mode = False
        self.answer_page = 0
        self.at_end = False
        self.q_pages = 1
        self.a_pages = 1
        self.refresh_pages()

    @property
    def total(self):
        return len(self.order)

    @property
    def current_test(self):
        return self.tests[self.order[self.position]]

    def refresh_pages(self):
        question_pages, answer_pages = self.page_provider(self.current_test)
        self.q_pages = max(1, int(question_pages))
        self.a_pages = max(1, int(answer_pages))

    def open_test(self, position):
        self.position = position
        self.page = 0
        self.answer_mode = False
        self.answer_page = 0
        self.refresh_pages()

    def handle_action(self, action):
        if action == "K1":
            self.previous()
        elif action == "K2":
            self.next()
        elif action == "K3":
            if self.answer_mode:
                self.close_answer()
            else:
                self.reveal()

    def previous(self):
        if self.at_end:
            self.at_end = False
            self.page = self.q_pages - 1
            return
        if self.answer_mode:
            if self.answer_page > 0:
                self.answer_page -= 1
            return
        if self.page > 0:
            self.page -= 1
        elif self.position > 0:
            self.open_test(self.position - 1)
            self.page = self.q_pages - 1

    def next(self):
        if self.at_end:
            return
        if self.answer_mode:
            if self.answer_page + 1 < self.a_pages:
                self.answer_page += 1
            return
        if self.page + 1 < self.q_pages:
            self.page += 1
        elif self.position + 1 < self.total:
            self.open_test(self.position + 1)
        else:
            self.at_end = True

    def reveal(self):
        """进入答案模式（当前题的任意一页按下 K3 都从答案第一页开始）。"""
        if self.at_end:
            return False
        if not self.answer_mode:
            self.answer_mode = True
            self.answer_page = 0
            return True
        return False

    def close_answer(self):
        if self.answer_mode:
            self.answer_mode = False
            return True
        return False


class PsychApp:
    """分类菜单 + 答题会话。selection=0 为“出题顺序”设置行，1..10 为分类。"""

    def __init__(self, chapters, order=None, rng=None, page_provider=None, persist=True):
        if not chapters:
            raise ValueError("题库为空")
        self.chapters = list(chapters)
        self.selection = 0
        self.order_mode = order if order in ORDER_LABELS else load_order_preference()
        self.rng = rng if rng is not None else random.Random()
        self.page_provider = page_provider
        self.persist = persist
        self.session = None

    @property
    def selected_chapter(self):
        if 1 <= self.selection <= len(self.chapters):
            return self.chapters[self.selection - 1]
        return None

    def toggle_order(self):
        self.order_mode = (ORDER_RANDOM if self.order_mode == ORDER_SEQUENTIAL
                           else ORDER_SEQUENTIAL)
        if self.persist:
            save_order_preference(self.order_mode)
        return self.order_mode

    def start_chapter(self, index):
        self.session = PsychSession(self.chapters[index], self.order_mode == ORDER_RANDOM,
                                    self.rng, self.page_provider)

    def handle_action(self, action):
        if action == "MENU":
            self.session = None
            return
        if self.session is not None:
            if action == "K3" and self.session.at_end:
                self.session = None
            else:
                self.session.handle_action(action)
            return
        total = len(self.chapters) + 1
        if action == "K1":
            self.selection = (self.selection - 1) % total
        elif action == "K2":
            self.selection = (self.selection + 1) % total
        elif action == "TOGGLE_ORDER":
            self.selection = 0
            self.toggle_order()
        elif action and action.startswith("OPEN_"):
            try:
                index = int(action[5:])
            except ValueError:
                return
            if 0 <= index < len(self.chapters):
                self.selection = index + 1
                self.start_chapter(index)
        elif action == "K3":
            if self.selection == 0:
                self.toggle_order()
            elif self.selected_chapter is not None:
                self.start_chapter(self.selection - 1)

    def handle_hold(self):
        """长按 K3：答案页→退出答案（单按 K3 同样退出）；答题中→返回分类；分类菜单→退出程序。"""
        if self.session is None:
            return True
        if self.session.answer_mode:
            self.session.close_answer()
        else:
            self.session = None
        return False


def wrap_text(text, font, max_width):
    lines = []
    line = ""
    for character in text:
        if character == "\n":
            lines.append(line)
            line = ""
        elif line and font.size(line + character)[0] > max_width:
            if (character in "，。！？；：、）】》”" and len(line) > 1
                    and font.size(line[-1] + character)[0] <= max_width):
                lines.append(line[:-1])
                line = line[-1] + character
            else:
                lines.append(line)
                line = character.lstrip()
        else:
            line += character
    if line or not lines:
        lines.append(line)
    return lines


class PsychDisplay:
    def __init__(self, screen):
        self.screen = screen
        self.width, self.height = screen.get_size()
        self.portrait = self.height > self.width
        self.fonts = {}
        self._cache = {}

        style = ui_theme.style()
        self.bg = style["bg"]
        self.panel = style["panel"]
        self.panel_hi = style["panel_hi"]
        self.deco = style["deco"]
        self.accent = style["accent"]
        self.ink = ui_theme.pick(self.panel, style["text"])
        self.muted = ui_theme.pick(self.panel, style["sub"])
        self.accent_ink = ui_theme.pick(self.panel, style["accent"])
        self.coral_ink = ui_theme.pick(self.panel, CORAL)
        self.hint_ink = ui_theme.pick(self.panel_hi, style["accent"])
        self.on_bg = ui_theme.pick(self.bg, style["text"])
        self.title_on_bg = ui_theme.pick(self.bg, style["title"])
        self.accent_on_bg = ui_theme.pick(self.bg, style["accent"])

        self.margin = 10
        self.menu_button = pygame.Rect(self.width - 32, 6 if self.portrait else 4, 24, 28)
        button_top = self.height - 39
        button_gap = 6
        button_width = (self.width - self.margin * 2 - button_gap * 2) // 3
        self.buttons = [
            pygame.Rect(self.margin + index * (button_width + button_gap), button_top,
                        button_width, 29)
            for index in range(3)
        ]

        card_top = 48 if self.portrait else 38
        self.card = pygame.Rect(self.margin, card_top, self.width - self.margin * 2,
                                button_top - 6 - card_top)
        self.inner_x = self.card.x + 11
        self.inner_w = self.card.width - 22

        # 分类菜单：设置行 + 2 列 × 5 行的分类网格
        self.setting_rect = pygame.Rect(self.margin, 48 if self.portrait else 40,
                                        self.width - self.margin * 2, 32 if self.portrait else 26)
        grid_top = self.setting_rect.bottom + 8
        grid_bottom = button_top - 6
        row_gap = 5 if self.portrait else 3
        col_gap = 6
        row_height = (grid_bottom - grid_top - row_gap * 4) // 5
        col_width = (self.width - self.margin * 2 - col_gap) // 2
        self.cell_rects = [
            pygame.Rect(self.margin + (index % 2) * (col_width + col_gap),
                        grid_top + (index // 2) * (row_height + row_gap),
                        col_width, row_height)
            for index in range(10)
        ]

    # ---------- 基础绘制工具 ----------

    def font(self, size):
        if size not in self.fonts:
            self.fonts[size] = spi_lcd.load_font(size)
        return self.fonts[size]

    def fit_font(self, text, width, max_size, min_size=10):
        size = max_size
        while size > min_size and self.font(size).size(text)[0] > width:
            size -= 1
        return self.font(size)

    # ---------- 分页排版 ----------

    def page_counts(self, test):
        layout = self.layout(test)
        return len(layout["q_pages"]), len(layout["a_pages"])

    def layout(self, test):
        key = test.get("id") if test.get("id") is not None else id(test)
        if key in self._cache:
            return self._cache[key]
        width = self.inner_w
        portrait = self.portrait

        title_size = 17 if portrait else 16
        title_lines = None
        for size in range(title_size, 10, -1):
            font = self.font(size)
            lines = wrap_text(test["title"], font, width)
            if len(lines) <= 2:
                title_size, title_lines = size, lines
                break
        if title_lines is None:
            title_size = 12
            title_lines = wrap_text(test["title"], self.font(12), width)
        title_font = self.font(title_size)
        title_top = self.card.y + 6 + (16 if portrait else 13) + 1
        sep_y = title_top + len(title_lines) * title_font.get_linesize() + 2
        content_top = sep_y + 4
        content_bottom = self.card.bottom - (6 if portrait else 5)
        content_rect = pygame.Rect(self.inner_x, content_top, width,
                                   max(30, content_bottom - content_top))

        q_size = 16 if portrait else 14
        o_size = 14 if portrait else 13
        n_size = 12 if portrait else 11
        a_size = 15 if portrait else 13

        # 题目页
        blocks = []
        series = len(test["questions"]) > 1
        if test.get("note"):
            paragraphs = [part.strip() for part in test["note"].split("\n") if part.strip()]
            for index, paragraph in enumerate(paragraphs):
                gap = 0 if (index == 0 and not blocks) else 3
                blocks.append(self._block("note", paragraph, n_size, width, gap=gap))
        q_groups = {}
        for index, question in enumerate(test["questions"]):
            pieces = []
            if series:
                label = str(question.get("number", index + 1))
                pieces.append(self._block("q", question["text"], q_size, width, mark="number",
                                          label=label, indent=24, gap=8 if index else 4))
            else:
                pieces.append(self._block("q", question["text"], q_size, width, mark="bar",
                                          indent=12, gap=4))
            inline = self._inline_block(question["options"], o_size, width)
            if inline is not None:
                inline["gap"] = 3
                pieces.append(inline)
            else:
                for option in question["options"]:
                    pieces.append(self._block("option", option["text"], o_size, width,
                                              mark="letter", label=option["label"], indent=26, gap=1))
            blocks.extend(self._group_blocks(pieces, q_groups))

        # 答案页
        answer_blocks = []
        a_groups = {}
        current_group = []
        for index, raw in enumerate(test["answers"]):
            text = raw.strip()
            if not text:
                continue
            label = None
            body = text
            heading = False
            match = re.match(r"^([A-M]\s*型|[A-M])(?:\s*[：:]\s*|\s+)(.+)$", text)
            if match:
                label = re.sub(r"\s+", "", match.group(1))
                body = match.group(2).strip()
            elif len(text) <= 26 and "。" not in text:
                heading = True
            font = self.font(a_size)
            indent = font.size(label + "　")[0] if label else 0
            lines = wrap_text(body, font, max(24, width - indent))
            block = {
                "kind": "answer", "label": label, "lines": lines, "size": a_size,
                "lh": font.get_linesize() + 1, "indent": indent, "heading": heading,
                "height": len(lines) * (font.get_linesize() + 1),
                "gap": 7 if (label or heading or index == 0) else 2,
            }
            if (label or heading) and current_group:
                answer_blocks.extend(self._group_blocks(current_group, a_groups))
                current_group = []
            current_group.append(block)
        if current_group:
            answer_blocks.extend(self._group_blocks(current_group, a_groups))

        layout = {
            "title_size": title_size,
            "title_lines": title_lines,
            "meta_y": self.card.y + 6,
            "title_top": title_top,
            "sep_y": sep_y,
            "content_rect": content_rect,
            "q_pages": self._flow(blocks, content_rect.height, q_groups),
            "a_pages": self._flow(answer_blocks, content_rect.height, a_groups),
        }
        self._cache[key] = layout
        return layout

    def _group_blocks(self, pieces, groups):
        """给同一道题的题干+选项（或同一条答案的标题+正文）编组，尽量整组不跨页。"""
        if not pieces:
            return []
        group_id = len(groups)
        total = 0
        for index, piece in enumerate(pieces):
            piece["group"] = group_id
            if index == 0:
                piece["group_first"] = True
            total += piece["height"] + (piece.get("gap", 0) if index else 0)
        groups[group_id] = total
        return pieces

    def _block(self, kind, text, size, width, mark=None, label=None, indent=0, gap=0):
        font = self.font(size)
        lines = wrap_text(text, font, max(24, width - indent))
        line_height = font.get_linesize() + 1
        return {
            "kind": kind, "mark": mark, "label": label, "indent": indent,
            "lines": lines, "size": size, "lh": line_height, "gap": gap,
            "height": len(lines) * line_height,
        }

    def _hint_block(self, text, size, width, gap):
        font = self.font(size)
        lines = wrap_text(text, font, width - 12)
        line_height = font.get_linesize() + 2
        return {
            "kind": "hint", "lines": lines, "size": size, "lh": line_height, "gap": gap,
            "height": len(lines) * line_height + 6,
        }

    def _inline_block(self, options, size, width):
        """短选项（如 是/否）排成一行，节省纵向空间。"""
        if not 2 <= len(options) <= 4:
            return None
        if any(len(option["text"]) > 9 for option in options):
            return None
        font = self.font(size)
        gap = 16
        cursor = 0
        segments = []
        for option in options:
            label_w = font.size(option["label"])[0]
            text_w = font.size(option["text"])[0]
            item_w = label_w + 4 + text_w
            if cursor and cursor + gap + item_w > width:
                return None
            segments.append({"dx": cursor, "label": option["label"], "text": option["text"]})
            cursor += gap + item_w
        if cursor > width:
            return None
        line_height = font.get_linesize() + 1
        return {"kind": "inline", "segs": segments, "size": size, "lh": line_height,
                "height": line_height, "gap": 2}

    def _flow(self, blocks, page_height, groups=None):
        pages = []
        current = []
        used = 0

        def flush():
            nonlocal current, used
            if current:
                pages.append(current)
            current = []
            used = 0

        for block in blocks:
            gap = block.get("gap", 0)
            if groups and block.get("group_first") and current:
                total = groups.get(block.get("group"), 0)
                if total <= page_height and used + gap + total > page_height:
                    flush()
            rest = dict(block)
            first = True
            while rest:
                lines = rest.get("lines", [])
                line_height = rest["lh"]
                gap_top = gap if (first and current) else 0
                height = rest["height"]
                if used + gap_top + height <= page_height:
                    item = dict(rest)
                    item["gap_top"] = gap_top
                    current.append(item)
                    used += gap_top + height
                    break
                can_split = len(lines) > 1 and rest["kind"] not in ("hint", "inline")
                if can_split:
                    space = page_height - used - gap_top
                    take = space // line_height
                    if take >= len(lines) or (take < 1):
                        take = 0
                    if take and take < len(lines) and (take >= 2 or not current):
                        piece = dict(rest)
                        piece["lines"] = lines[:take]
                        piece["height"] = take * line_height
                        piece["gap_top"] = gap_top
                        if not first:
                            piece["label"] = None
                            piece["mark"] = None
                        current.append(piece)
                        used += gap_top + take * line_height
                        flush()
                        rest = dict(rest)
                        rest["lines"] = lines[take:]
                        rest["height"] = len(rest["lines"]) * line_height
                        rest["label"] = None
                        rest["mark"] = None
                        first = False
                        gap = 0
                        continue
                if current:
                    flush()
                    continue
                # 空页仍放不下：强制放到本页，避免死循环
                item = dict(rest)
                item["gap_top"] = 0
                current.append(item)
                used += height
                break
        flush()
        if not pages:
            pages = [[]]
        return pages

    # ---------- 绘制：菜单 ----------

    def _draw_header(self, session=None):
        center = (26, 22 if self.portrait else 19)
        pygame.draw.circle(self.screen, (255, 230, 160), center, 17)
        pygame.draw.circle(self.screen, YELLOW, center, 13)
        heart = self.font(15).render("心", True, CORAL)
        self.screen.blit(heart, heart.get_rect(center=center))
        title = self.font(20 if self.portrait else 19).render("心理测验", True, self.title_on_bg)
        self.screen.blit(title, (48, 9 if self.portrait else 6))
        if session is None:
            return
        progress = "%d/%d" % (session.position + 1, session.total)
        image = self.font(12).render(progress, True, self.accent_on_bg)
        self.screen.blit(image, image.get_rect(midright=(self.menu_button.left - 5, center[1])))
        rect = self.menu_button
        pygame.draw.rect(self.screen, ANSWER_PILL, rect, border_radius=6)
        icon_color = ui_theme.readable(ANSWER_PILL)
        pygame.draw.lines(self.screen, icon_color, False,
                          [(rect.x + 5, rect.y + 13), (rect.centerx, rect.y + 7),
                           (rect.right - 5, rect.y + 13)], 2)
        pygame.draw.rect(self.screen, icon_color, (rect.x + 7, rect.y + 13, 10, 8), 2)

    def _draw_footer(self, labels, enabled):
        for index, rect in enumerate(self.buttons):
            color = FOOTER_COLORS[index] if enabled[index] else FOOTER_DISABLED
            text_color = FOOTER_TEXT if enabled[index] else FOOTER_DISABLED_TEXT
            pygame.draw.rect(self.screen, color, rect, border_radius=6)
            image = self.font(13).render(labels[index], True, text_color)
            self.screen.blit(image, image.get_rect(center=rect.center))

    def draw_menu(self, app):
        self.screen.fill(self.bg)
        self._draw_header(None)
        self._draw_setting_row(app)
        for index, chapter in enumerate(app.chapters[:10]):
            self._draw_chapter_cell(index, chapter, app.selection == index + 1)
        third = "切换" if app.selection == 0 else "进入"
        self._draw_footer(("上一项", "下一项", third), (True, True, True))

    def _draw_setting_row(self, app):
        rect = self.setting_rect
        selected = app.selection == 0
        fill = self.panel_hi if selected else self.panel
        pygame.draw.rect(self.screen, fill, rect, border_radius=7)
        pygame.draw.rect(self.screen, self.accent if selected else self.deco, rect,
                         2 if selected else 1, border_radius=7)
        badge = (rect.x + 16, rect.centery)
        pygame.draw.circle(self.screen, self.accent, badge, 10)
        icon = self.font(12).render("序", True, ui_theme.readable(self.accent))
        self.screen.blit(icon, icon.get_rect(center=badge))
        label = self.font(14 if self.portrait else 13).render(
            "出题顺序", True, ui_theme.pick(fill, self.ink))
        self.screen.blit(label, label.get_rect(midleft=(rect.x + 32, rect.centery)))

        seg_w = 40 if self.portrait else 38
        seg_h = 20 if self.portrait else 18
        seg_gap = 3
        x0 = rect.right - 8 - seg_w * 2 - seg_gap
        y0 = rect.centery - seg_h // 2
        for index, (mode, text) in enumerate(((ORDER_SEQUENTIAL, "顺序"), (ORDER_RANDOM, "随机"))):
            segment = pygame.Rect(x0 + index * (seg_w + seg_gap), y0, seg_w, seg_h)
            if app.order_mode == mode:
                pygame.draw.rect(self.screen, self.accent, segment, border_radius=5)
                color = ui_theme.readable(self.accent)
            else:
                idle_fill = ui_theme.shift(fill, 14)
                pygame.draw.rect(self.screen, idle_fill, segment, border_radius=5)
                color = ui_theme.pick(idle_fill, self.muted)
            image = self.font(12 if self.portrait else 11).render(text, True, color)
            self.screen.blit(image, image.get_rect(center=segment.center))

    def _draw_chapter_cell(self, index, chapter, selected):
        rect = self.cell_rects[index]
        fill = self.panel_hi if selected else self.panel
        pygame.draw.rect(self.screen, fill, rect, border_radius=6)
        pygame.draw.rect(self.screen, self.accent if selected else self.deco, rect,
                         2 if selected else 1, border_radius=6)
        color = CHAPTER_COLORS[index % len(CHAPTER_COLORS)]
        radius = 9 if self.portrait else 8
        center = (rect.x + radius + 5, rect.centery)
        pygame.draw.circle(self.screen, color, center, radius)
        number = self.font(11 if self.portrait else 10).render(str(index + 1), True, ui_theme.readable(color))
        self.screen.blit(number, number.get_rect(center=center))
        text_width = rect.width - (radius * 2 + 5) - 5
        font = self.fit_font(chapter["name"], text_width, 13 if self.portrait else 15, 9)
        image = font.render(chapter["name"], True, ui_theme.pick(fill, self.ink))
        self.screen.blit(image, image.get_rect(midleft=(rect.x + radius * 2 + 8, rect.centery)))

    # ---------- 绘制：答题 ----------

    def draw(self, app):
        session = app.session
        if session is None:
            self.draw_menu(app)
            return
        self.screen.fill(self.bg)
        self._draw_header(session)
        pygame.draw.rect(self.screen, self.panel, self.card, border_radius=9)
        pygame.draw.rect(self.screen, self.deco, self.card, 1, border_radius=9)
        if session.at_end:
            self._draw_end_card()
            self._draw_footer(("上一题", "看完啦", "返回"), (True, False, True))
            return
        test = session.current_test
        layout = self.layout(test)
        self._draw_card_head(session, layout)
        if session.answer_mode:
            pages = layout["a_pages"]
            page = min(session.answer_page, len(pages) - 1)
            self._draw_blocks(pages[page], layout["content_rect"])
            self._draw_footer(("上页", "下页", "退出"),
                              (session.answer_page > 0, session.answer_page + 1 < len(pages), True))
        else:
            pages = layout["q_pages"]
            page = min(session.page, len(pages) - 1)
            self._draw_blocks(pages[page], layout["content_rect"])
            can_prev = session.page > 0 or session.position > 0
            self._draw_footer(("上一页", "下一页", "答案"), (can_prev, True, True))

    def _draw_card_head(self, session, layout):
        test = session.current_test
        y = layout["meta_y"]
        if session.answer_mode:
            badge, badge_color, detail = "答案", self.coral_ink, "K3 退出"
            page_text = "%d/%d" % (session.answer_page + 1, session.a_pages)
        else:
            if test.get("series"):
                branch = bool(test.get("branch"))
                badge = "跳转题" if branch else "系列题"
                badge_color = self.accent_ink
                detail = "按箭头跳题" if branch else "记下每题答案"
            else:
                badge, badge_color, detail = "单题", self.accent_ink, None
            page_text = "%d/%d" % (session.page + 1, session.q_pages)
        image = self.font(12).render(badge, True, badge_color)
        self.screen.blit(image, (self.inner_x, y))
        if detail:
            detail_image = self.font(11).render("· " + detail, True, self.muted)
            self.screen.blit(detail_image, (self.inner_x + image.get_width() + 4, y + 1))
        page_image = self.font(11).render(page_text, True, self.muted)
        self.screen.blit(page_image, page_image.get_rect(
            topright=(self.inner_x + self.inner_w, y + 1)))

        font = self.font(layout["title_size"])
        top = layout["title_top"]
        for line in layout["title_lines"]:
            image = font.render(line, True, self.ink)
            self.screen.blit(image, (self.inner_x, top))
            top += font.get_linesize()
        pygame.draw.line(self.screen, self.deco, (self.inner_x, layout["sep_y"]),
                         (self.inner_x + self.inner_w, layout["sep_y"]))

    def _draw_blocks(self, blocks, rect):
        y = rect.y
        for block in blocks:
            y += block.get("gap_top", 0)
            kind = block["kind"]
            size = block["size"]
            font = self.font(size)
            line_height = block["lh"]
            height = block.get("height", len(block.get("lines", [])) * line_height)
            if kind == "inline":
                for segment in block["segs"]:
                    label = font.render(segment["label"], True, self.accent_ink)
                    self.screen.blit(label, (rect.x + segment["dx"], y))
                    text = font.render(segment["text"], True, self.ink)
                    self.screen.blit(text, (rect.x + segment["dx"] + label.get_width() + 4, y))
            elif kind == "hint":
                box = pygame.Rect(rect.x, y, rect.width, height)
                pygame.draw.rect(self.screen, self.panel_hi, box, border_radius=5)
                top = y + 3
                for line in block["lines"]:
                    image = font.render(line, True, self.hint_ink)
                    self.screen.blit(image, (rect.x + 6, top))
                    top += line_height
            else:
                lines = block.get("lines", [])
                indent = block.get("indent", 0)
                mark = block.get("mark")
                text_x = rect.x + indent
                if kind == "q" and mark == "number":
                    radius = 9
                    center = (rect.x + radius, y + line_height // 2 - 1)
                    pygame.draw.circle(self.screen, self.accent, center, radius)
                    number = self.font(12).render(str(block["label"]), True, ui_theme.readable(self.accent))
                    self.screen.blit(number, number.get_rect(center=center))
                elif kind == "q" and mark == "bar":
                    pygame.draw.rect(self.screen, self.accent, (rect.x, y + 2, 4, max(6, height - 4)),
                                     border_radius=2)
                elif kind == "option" and mark == "letter":
                    label = self.font(max(11, size - 1)).render(str(block["label"]), True, self.accent_ink)
                    self.screen.blit(label, (rect.x + 8, y + 1))
                elif kind == "answer" and block.get("label"):
                    label = font.render(block["label"], True, self.coral_ink)
                    self.screen.blit(label, (rect.x, y))
                if kind == "note":
                    color = self.muted
                elif kind == "answer":
                    color = self.accent_ink if block.get("heading") else self.ink
                else:
                    color = self.ink
                top = y
                for line in lines:
                    image = font.render(line, True, color)
                    self.screen.blit(image, (text_x, top))
                    top += line_height
            y += height

    def _draw_end_card(self):
        card = self.card
        center = (card.centerx, card.y + 58)
        pygame.draw.circle(self.screen, (255, 230, 160), center, 28)
        pygame.draw.circle(self.screen, YELLOW, center, 21)
        pygame.draw.lines(self.screen, CORAL, False,
                          [(center[0] - 9, center[1] + 1), (center[0] - 3, center[1] + 7),
                           (center[0] + 10, center[1] - 8)], 4)
        title = self.font(18).render("这个分类的题目都看完啦！", True, self.ink)
        self.screen.blit(title, title.get_rect(center=(card.centerx, card.y + 118)))
        hint = self.font(12).render("按 K3 返回分类列表，按 K1 回到上一题", True, self.muted)
        self.screen.blit(hint, hint.get_rect(center=(card.centerx, card.y + 148)))
        if card.height > 180:
            sub = self.font(12).render("换个分类，继续了解自己吧", True, self.accent_ink)
            self.screen.blit(sub, sub.get_rect(center=(card.centerx, card.y + 176)))


def psych_event_action(event, display, app):
    if event.type == pygame.QUIT:
        return "QUIT"
    if event.type == pygame.KEYDOWN:
        if event.key in (pygame.K_ESCAPE, pygame.K_q):
            return "QUIT"
        if event.key == pygame.K_BACKSPACE:
            return "MENU" if app.session is not None else "QUIT"
        return {pygame.K_1: "K1", pygame.K_2: "K2", pygame.K_3: "K3",
                pygame.K_KP1: "K1", pygame.K_KP2: "K2", pygame.K_KP3: "K3",
                pygame.K_RETURN: "K3", pygame.K_KP_ENTER: "K3"}.get(event.key)
    if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
        position = spi_lcd.mouse_position(event)
        if position is None:
            return None
        for name, rect in zip(("K1", "K2", "K3"), display.buttons):
            if rect.collidepoint(position):
                return name
        if app.session is not None:
            if display.menu_button.collidepoint(position):
                return "MENU"
        else:
            if display.setting_rect.collidepoint(position):
                return "TOGGLE_ORDER"
            for index, rect in enumerate(display.cell_rects):
                if rect.collidepoint(position):
                    return "OPEN_%d" % index
    return None


def main():
    # 需要按键音：必须早于 spi_lcd.init() 声明声音
    audio_output.prepare()
    if spi_lcd.is_simulate():
        spi_lcd.WINDOW_SCALE = 2
        if "--landscape" in sys.argv:
            os.environ["POKEMON_PORTRAIT"] = "0"
        elif "--portrait" in sys.argv:
            os.environ["POKEMON_PORTRAIT"] = "1"
        else:
            os.environ.setdefault("POKEMON_PORTRAIT", "1")
    screen = spi_lcd.init()
    buttons = None
    sound = sfx_helper.SFX(sfx_helper.game_media(__file__))
    try:
        if not spi_lcd.is_simulate():
            try:
                gpio = importlib.import_module("RPi.GPIO")
                buttons = GPIOButtons(gpio)
            except Exception as error:
                raise RuntimeError("GPIO 初始化失败，请检查 RPi.GPIO 和按键连接。") from error
        else:
            pygame.display.set_caption("心理测验")
        display = PsychDisplay(screen)
        chapters = load_chapters()
        app = PsychApp(chapters, page_provider=display.page_counts)
        hold = spi_lcd.SimulatedHold("K3", "HOLD_K3", wheel_support.QUIT_HOLD_SECONDS)
        clock = pygame.time.Clock()
        running = True
        print("心理测验已启动：K1 上一页，K2 下一页，K3 显示答案/退出答案；长按 K3 返回分类/退出程序。")
        while running:
            clock.tick(30)
            if buttons is None:
                actions = [hold.process_event(event, psych_event_action(event, display, app))
                           for event in pygame.event.get()]
                actions.append(hold.poll())
            else:
                actions = buttons.poll()
            for action in actions:
                if action in ("K1", "K2", "K3"):
                    sound.button()
                if action == "QUIT":
                    running = False
                    break
                if action == "HOLD_K3":
                    if app.handle_hold():
                        running = False
                    break
                app.handle_action(action)
            if running:
                display.draw(app)
                present_frame(screen)
    finally:
        sound.close()
        if buttons is not None:
            buttons.cleanup()
        pygame.quit()


if __name__ == "__main__":
    main()
