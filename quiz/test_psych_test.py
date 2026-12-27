import os
import random
import sys
import unittest

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pygame

import psych_test as psych


def make_test(identifier, title, questions, answers, **extra):
    test = {"id": identifier, "title": title, "note": "", "questions": questions, "answers": answers}
    if len(questions) > 1:
        test["series"] = True
        test["branch"] = bool(extra.get("branch"))
        test["hint"] = extra.get("hint", "")
    return test


def option(label, text):
    return {"label": label, "text": text}


CHAPTERS = [
    {"name": "甲类", "title": "第一章 甲类", "description": "", "tests": [
        make_test(1, "第一题", [{"text": "你喜欢的颜色？", "options": [option("A", "红色")]}], ["A 红色代表热情"]),
        make_test(2, "第二题", [{"text": "你的选择？", "options": [option("A", "是")]}], ["A 是的"]),
        make_test(3, "第三题", [
            {"number": 1, "text": "第一问", "options": [option("A", "是"), option("B", "否")]},
            {"number": 2, "text": "第二问", "options": [option("A", "是"), option("B", "否")]},
        ], ["A 得分高", "B 得分低"], hint="请记下每题所选答案，方便最后对照评分"),
    ]},
    {"name": "乙类", "title": "第二章 乙类", "description": "", "tests": [
        make_test(4, "第四题", [{"text": "最后一问？", "options": [option("A", "会")]}], ["A 会"]),
    ]},
]


class ChapterDataTests(unittest.TestCase):
    def test_reads_full_book_into_ten_chapters(self):
        chapters = psych.load_chapters()
        self.assertEqual(len(chapters), 10)
        self.assertEqual(chapters[0]["name"], "自我认识测试")
        self.assertEqual(chapters[-1]["name"], "情绪测试")
        self.assertEqual(sum(len(chapter["tests"]) for chapter in chapters), 500)
        for chapter in chapters:
            for test in chapter["tests"]:
                self.assertTrue(test["title"])
                self.assertTrue(test["questions"])
                self.assertTrue(test["answers"])
                for question in test["questions"]:
                    self.assertTrue(question["text"])
                if len(test["questions"]) > 1:
                    self.assertTrue(test["series"])
                    self.assertTrue(test["hint"])

    def test_rejects_empty_bank(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "bank.json")
            with open(path, "w", encoding="utf-8") as output:
                json.dump({"chapters": []}, output)
            with self.assertRaises(ValueError):
                psych.load_chapters(path)


class MenuTests(unittest.TestCase):
    def test_selection_wraps_over_setting_and_chapters(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        self.assertEqual(app.selection, 0)
        app.handle_action("K1")
        self.assertEqual(app.selection, len(CHAPTERS))  # 最后一项是最后一个分类
        app.handle_action("K2")
        self.assertEqual(app.selection, 0)
        app.handle_action("K2")
        self.assertEqual(app.selection, 1)
        self.assertEqual(app.selected_chapter["name"], "甲类")

    def test_k3_toggles_order_on_setting_row_and_opens_chapter_otherwise(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        app.handle_action("K3")
        self.assertEqual(app.order_mode, psych.ORDER_RANDOM)
        self.assertIsNone(app.session)
        app.handle_action("TOGGLE_ORDER")
        self.assertEqual(app.order_mode, psych.ORDER_SEQUENTIAL)
        app.handle_action("K2")
        app.handle_action("K3")
        self.assertIsNotNone(app.session)
        self.assertEqual(app.session.current_test["id"], 1)

    def test_open_action_enters_chapter_and_menu_returns(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        app.handle_action("OPEN_1")
        self.assertEqual(app.selection, 2)
        self.assertEqual(app.session.chapter["name"], "乙类")
        app.handle_action("MENU")
        self.assertIsNone(app.session)
        self.assertEqual(app.selection, 2)

    def test_random_order_keeps_all_tests(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_RANDOM, rng=random.Random(5), persist=False)
        app.handle_action("K2")
        app.handle_action("K3")
        order = app.session.order
        self.assertEqual(sorted(order), list(range(len(CHAPTERS[0]["tests"]))))


class SessionTests(unittest.TestCase):
    def setUp(self):
        # 第 1、2 题题目页 1 页答案 1 页；第 3 题题目页 2 页答案 2 页
        pages = {1: (1, 1), 2: (1, 1), 3: (2, 2)}
        self.chapter = CHAPTERS[0]
        self.session = psych.PsychSession(self.chapter, page_provider=lambda test: pages[test["id"]])

    def test_next_flips_page_then_moves_to_next_test(self):
        session = self.session
        self.assertEqual(session.page, 0)
        session.next()
        self.assertEqual(session.position, 1)
        self.assertEqual(session.page, 0)
        session.next()
        self.assertEqual(session.position, 2)
        self.assertEqual(session.page, 0)
        session.next()
        self.assertEqual((session.position, session.page), (2, 1))
        session.next()
        self.assertTrue(session.at_end)

    def test_previous_returns_from_end_and_crosses_to_last_page(self):
        session = self.session
        session.open_test(2)
        session.next()
        session.next()
        self.assertTrue(session.at_end)
        session.previous()
        self.assertFalse(session.at_end)
        self.assertEqual((session.position, session.page), (2, 1))
        session.previous()
        self.assertEqual(session.page, 0)
        session.previous()
        self.assertEqual((session.position, session.page), (1, 0))
        session.previous()
        session.previous()  # 第一题第一页，无路可退
        self.assertEqual((session.position, session.page), (0, 0))

    def test_answer_mode_pages_and_close(self):
        session = self.session
        session.open_test(2)
        self.assertTrue(session.reveal())
        self.assertTrue(session.answer_mode)
        self.assertEqual(session.answer_page, 0)
        self.assertFalse(session.reveal())
        session.next()
        self.assertEqual(session.answer_page, 1)
        session.next()
        self.assertEqual(session.answer_page, 1)  # 末页不再前进
        session.previous()
        self.assertEqual(session.answer_page, 0)
        # 答题页的翻页状态不受答案翻页影响
        self.assertEqual((session.position, session.page), (2, 0))
        self.assertTrue(session.close_answer())
        self.assertFalse(session.answer_mode)

    def test_k3_enters_and_leaves_answer_page(self):
        pages = {1: (2, 2), 2: (1, 1), 3: (2, 2)}
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        app.handle_action("K2")
        app.handle_action("K3")
        session = app.session
        session.page_provider = lambda test: pages[test["id"]]
        session.refresh_pages()
        app.handle_action("K2")  # 翻到第 2 页
        self.assertEqual(session.page, 1)
        app.handle_action("K3")  # 显示答案
        self.assertTrue(session.answer_mode)
        self.assertEqual(session.answer_page, 0)
        app.handle_action("K3")  # 单按 K3 即退出答案，回到原来那一页
        self.assertFalse(session.answer_mode)
        self.assertEqual((session.position, session.page), (0, 1))

    def test_k3_on_end_screen_leaves_session(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        app.handle_action("K2")
        app.handle_action("K3")
        app.session.open_test(2)
        app.session.q_pages = 1
        app.handle_action("K2")
        self.assertTrue(app.session.at_end)
        app.handle_action("K3")
        self.assertIsNone(app.session)

    def test_hold_semantics(self):
        app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL, persist=False)
        self.assertTrue(app.handle_hold())  # 分类菜单：退出程序
        app.handle_action("K2")
        app.handle_action("K3")
        app.handle_action("K3")
        self.assertTrue(app.session.answer_mode)
        self.assertFalse(app.handle_hold())  # 答案页长按：同样只是退出答案
        self.assertIsNotNone(app.session)
        self.assertFalse(app.session.answer_mode)
        self.assertFalse(app.handle_hold())  # 答题中：返回分类
        self.assertIsNone(app.session)


class WrapTests(unittest.TestCase):
    def setUp(self):
        pygame.font.init()

    def test_wrap_text_avoids_leading_punctuation(self):
        font = pygame.font.Font(None, 13)
        text = "这是一段足够长的测试文本，用来验证换行时标点不会跑到行首。"
        lines = psych.wrap_text(text, font, 40)
        self.assertGreater(len(lines), 1)
        self.assertEqual("".join(lines), text)
        for line in lines[1:]:
            self.assertNotIn(line[0], "，。！？；：、")


class LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pygame.font.init()

    def test_every_page_fits_inside_content_area(self):
        from unittest.mock import patch
        chapters = psych.load_chapters()
        for size in ((240, 320), (320, 240)):
            with self.subTest(size=size), patch.object(psych.spi_lcd, "_pygame", pygame):
                display = psych.PsychDisplay(pygame.Surface(size))
                for chapter in chapters:
                    for test in chapter["tests"]:
                        layout = display.layout(test)
                        for kind in ("q_pages", "a_pages"):
                            self.assertGreaterEqual(len(layout[kind]), 1)
                            for page in layout[kind]:
                                used = sum(block.get("gap_top", 0) + block["height"] for block in page)
                                self.assertLessEqual(used, layout["content_rect"].height,
                                                     "%s 页溢出: %s" % (test["title"], kind))

    def test_series_and_single_tests_render_without_error(self):
        from unittest.mock import patch
        for size in ((240, 320), (320, 240)):
            with self.subTest(size=size), patch.object(psych.spi_lcd, "_pygame", pygame):
                surface = pygame.Surface(size)
                display = psych.PsychDisplay(surface)
                app = psych.PsychApp(CHAPTERS, order=psych.ORDER_SEQUENTIAL,
                                     page_provider=display.page_counts, persist=False)
                display.draw(app)
                app.handle_action("K2")
                app.handle_action("K3")
                display.draw(app)
                display.draw(app)  # 系列题首页
                app.handle_action("K3")
                display.draw(app)  # 答案页
                app.session.at_end = True
                display.draw(app)  # 结束页
                self.assertEqual(surface.get_size(), size)


if __name__ == "__main__":
    unittest.main()
