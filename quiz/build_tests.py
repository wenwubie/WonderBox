"""从 EPUB 提取《越玩越成功：全世界成功者正在玩的500个心理测试》题库。

输出 psych_tests.json：10 个章节（分类）× 500 道测试题，每题含题干/选项/答案。
重新生成：python quiz/build_tests.py
"""

import html
import json
import os
import re
import sys
import zipfile


HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(HERE, "psych_tests.json")
CHAPTER_FILES = ["OEBPS/text%05d.html" % index for index in range(11, 21)]

TITLE_RE = re.compile(r"^(\d+)\s*[.、．]\s*(.+)$")
OPTION_RE = re.compile(r"^([A-M])(?:\s*[.、．：:]\s*|\s+)(.+)$")
SUB_RE = re.compile(r"^(\d+)(?:\s*[.、．]\s*|\s+)(.+)$")
ARROW_END_RE = re.compile(r"(?:→|-->)\s*(?:[A-H]\s*型|[A-H]|\d+)\s*$")
SCORE_END_RE = re.compile(r"(?:——|→)\s*\d+\s*分\s*$")

# 书中没有印出选项的系列测试（多为“是/否”自评量表），按题目说明补齐选项。
# 值为 (选项文字, ...)，选项标签 A、B、C… 自动生成。
MANUAL_OPTIONS = {
    76: ("是", "否"),
    81: ("是", "否"),
    99: ("是", "不是"),
    204: ("是", "否", "有时是，有时否"),
    207: ("A 不超过1天", "B 1-2天", "C 3-4天", "D 5-7天"),
    209: ("是", "否"),
    213: ("是", "否"),
    215: ("是", "否"),
    218: ("没有或很少时间", "小部分时间", "相当多时间", "绝大部分或全部时间"),
    220: ("没有", "很轻", "中等", "偏重", "严重"),
    221: ("是", "否"),
    223: ("完全同意", "部分同意", "基本不同意", "完全不同意"),
    225: ("是", "否"),
    227: ("是", "否"),
    228: ("没有", "少有", "常有", "一直有"),
    229: ("没有", "轻度", "中度", "严重"),
    231: ("是", "否"),
    313: ("是", "不知道", "不是"),
    348: ("同意", "不同意"),
    406: ("是", "否"),
    423: ("是", "否"),
    454: ("是", "否"),
    480: ("有", "无"),
    483: ("是", "否"),
}

# 跳转型测试（选项形如 “YES→3”“……→作者推荐”），统一成 “是 → 第3题” 样式。
BRANCH_TESTS = {94, 139, 255, 301, 357, 360, 408}
# 选项未印字母、需按行识别的测试。
SCORE_OPTION_TESTS = {453}

# 书里少量答案说明被排进了题目区（缺少答案引导行），这里补回答案。
ANSWER_PREFIX_OVERRIDES = {
    406: [
        "4、8、13题答“非”得1分，其他题答“是”得1分。请统计总分。",
        "12分—20分：A型性格",
        "0分—9分：B型性格",
        "10分—11分：介于两者之间",
    ],
    481: [
        "计分方法：",
        "第1—3题：A、B、C各选项对应分数分别为3、1、2。",
        "第4—7题：A、B、C各选项对应分数分别为3、2、1。",
        "第8—10题：A、B、C各选项对应分数分别为2、1、3。",
    ],
}
# 这些测试的计分说明被排进了题目区末尾，解析前去掉（已补进答案区）。
TRAILING_Q_DROP = {406: 4, 481: 3}


def clean(text):
    """合并 HTML 排版换行，保留普通空格（选项标签靠空格分隔）。"""
    text = html.unescape(text)
    text = text.replace("\xa0", " ").replace("\u3000", "　")
    text = re.sub(r"\s*\r?\n\s*", "", text)
    return text.strip()


def join_text(left, right):
    """拼接被 EPUB 拆成两段的同一句话。"""
    if not left:
        return right
    if not right:
        return left
    if left[-1] in "，。！？；：、）》”’" or right[0] in "，。！？；：、）》”’":
        return left + right
    return left + right


def read_paragraphs(archive, filename):
    raw = archive.read(filename).decode("utf-8")
    body = raw.split("<body>", 1)[1].split("</body>", 1)[0]
    heading = ""
    match = re.search(r"<h[1-6][^>]*>(.*?)</h[1-6]>", body, re.S)
    if match:
        heading = clean(re.sub(r"<[^>]+>", "", match.group(1)))
        body = body[match.end():]
    paragraphs = []
    for match in re.finditer(r"<p[^>]*>(.*?)</p>", body, re.S):
        inner = match.group(1)
        bold = "<b>" in inner
        text = clean(re.sub(r"<[^>]+>", "", inner))
        if not text:
            continue
        paragraphs.append({"text": text, "bold": bold})
    return heading, paragraphs


def split_chapter(heading, paragraphs):
    """返回 (分类名, 完整章名, 章节导语, 测试原始列表)。"""
    full_title = re.sub(r"\s+", " ", heading).strip()
    if "——" in full_title:
        name = full_title.split("——", 1)[1].strip()
    else:
        name = re.sub(r"^第[一二三四五六七八九十]+章\s*", "", full_title)
    intro = []
    tests = []
    current = None
    for para in paragraphs:
        text, bold = para["text"], para["bold"]
        match = TITLE_RE.match(text) if bold else None
        if match:
            current = {
                "id": int(match.group(1)),
                "title": match.group(2).strip(),
                "q": [],
                "a": [],
                "in_answer": False,
            }
            tests.append(current)
        elif current is None:
            intro.append(text)
        elif re.fullmatch(r"答案[：:]?", text) and not current["in_answer"]:
            current["in_answer"] = True
        elif current["in_answer"]:
            current["a"].append(text)
        else:
            current["q"].append(text)
    description = "\n".join(intro).strip()
    return name, full_title, description, tests


def is_series(lines):
    numbers = []
    for line in lines:
        match = SUB_RE.match(line)
        if match:
            numbers.append(int(match.group(1)))
    return numbers[:2] == [1, 2]


def arrow_options(line):
    """把 “YES→3　　NO→2” 这类同行并列的选项拆开。"""
    parts = [part.strip() for part in re.split(r"[　 ]{2,}", line) if part.strip()]
    return parts


def inline_options(line):
    """把 “A.  是　B. 否” 这类同行并列的选项拆成 [(标签, 文字), ...]。"""
    match = OPTION_RE.match(line)
    if not match:
        return []
    label, rest = match.group(1), match.group(2)
    pieces = re.split(r"(?:[　]|\s{2,})\s*([A-M])[.、．:：]\s*", rest)
    if len(pieces) < 3:
        return [(label, rest.strip())]
    result = [(label, pieces[0].strip())]
    for index in range(1, len(pieces), 2):
        if index + 1 < len(pieces):
            result.append((pieces[index], pieces[index + 1].strip()))
    return result


def normalize_branch_text(text):
    """跳转型选项：YES→3 变成 “是 → 第3题”，A型 → “A型结果”。"""
    text = re.sub(r"\bYES\b", "是", text, flags=re.I)
    text = re.sub(r"\bNO\b", "否", text, flags=re.I)

    def target(match):
        value = re.sub(r"\s+", "", match.group(1))
        if value.endswith("型"):
            return " → " + value
        if value.isalpha():
            return " → %s型" % value
        return " → 第%s题" % value

    return re.sub(r"\s*(?:→|-->)\s*([A-H]\s*型|[A-H]|\d+)\s*$", target, text)


def add_choices(question, choices):
    """按顺序追加 [(标签, 文字)]；标签不连续时返回 False 且不改动。"""
    start = len(question["options"])
    for offset, (label, text) in enumerate(choices):
        if label != chr(ord("A") + start + offset) or not text:
            return False
    for label, text in choices:
        question["options"].append({"label": label, "text": text})
    return True


def parse_question_block(lines, test_id):
    """把题目区解析成 (导语, 问题列表)。每个问题含 text 与 options。"""
    lines = [line.strip() for line in lines if line.strip()]
    note = []
    questions = []
    if not lines:
        return "", []

    branch = test_id in BRANCH_TESTS
    score_options = test_id in SCORE_OPTION_TESTS

    if not is_series(lines):
        # 单题：选项之前最后一段是题干，更早的段落是导语。
        first_option = next((i for i, line in enumerate(lines) if OPTION_RE.match(line)), len(lines))
        before = lines[:first_option]
        note = before[:-1] if len(before) > 1 else []
        question = {"text": before[-1] if before else "", "options": []}
        for line in lines[first_option:]:
            choices = inline_options(line)
            if choices and add_choices(question, choices):
                continue
            if question["options"]:
                question["options"][-1]["text"] = join_text(question["options"][-1]["text"], line)
            else:
                question["text"] = join_text(question["text"], line)
        return "\n".join(note), [question]

    # 系列题：题号前若有成组的选项定义（如 “A. 从来不 / B. 有时候 …”），作为所有题目的共用选项。
    shared = []
    pending = []

    def flush_pending():
        if len(pending) >= 2:
            shared.extend({"label": label, "text": text} for label, text, _ in pending)
        else:
            note.extend(raw for _, _, raw in pending)
        pending.clear()

    last_kind = None
    last_number = 0
    for line in lines:
        match = SUB_RE.match(line)
        # 书里个别题号缺失（如 12 后直接 14），允许跳 1 个号，避免后续整段被并入上一题
        if match and ((not questions and int(match.group(1)) == 1)
                      or (questions and int(match.group(1)) in (last_number + 1, last_number + 2))):
            if pending:
                flush_pending()
            last_number = int(match.group(1))
            questions.append({
                "number": last_number,
                "text": match.group(2).strip(),
                "options": [dict(option) for option in shared],
            })
            last_kind = "q"
            continue
        if not questions:
            if OPTION_RE.match(line):
                choices = inline_options(line)
                if len(choices) == 1 and choices[0][0] == chr(ord("A") + len(pending)):
                    pending.append((choices[0][0], choices[0][1], line))
                    continue
            if pending:
                flush_pending()
            note.append(line)
            last_kind = "note"
            continue
        question = questions[-1]
        choices = inline_options(line)
        if choices and add_choices(question, choices):
            last_kind = "option"
            continue
        last_option = question["options"][-1] if question["options"] else None
        previous_incomplete = last_option is not None and not ARROW_END_RE.search(last_option["text"])
        if branch and ARROW_END_RE.search(line) and not previous_incomplete:
            parts = arrow_options(line)
            if len(parts) > 1 and all(ARROW_END_RE.search(part) for part in parts):
                for part in parts:
                    question["options"].append({
                        "label": chr(ord("A") + len(question["options"])),
                        "text": part,
                    })
            else:
                question["options"].append({
                    "label": chr(ord("A") + len(question["options"])),
                    "text": line,
                })
            last_kind = "option"
            continue
        if score_options and SCORE_END_RE.search(line):
            question["options"].append({
                "label": chr(ord("A") + len(question["options"])),
                "text": line,
            })
            last_kind = "option"
            continue
        if last_kind == "option" and question["options"]:
            question["options"][-1]["text"] = join_text(question["options"][-1]["text"], line)
        else:
            question["text"] = join_text(question["text"], line)
    if pending:
        flush_pending()

    # 跳转型测试里选项已自带箭头，补上中文与页码格式
    if branch:
        for question in questions:
            for option in question["options"]:
                option["text"] = normalize_branch_text(option["text"])

    if test_id in MANUAL_OPTIONS and all(not question["options"] for question in questions):
        choices = MANUAL_OPTIONS[test_id]
        for question in questions:
            for index, choice in enumerate(choices):
                label = chr(ord("A") + index)
                text = choice
                # 207 的选项文字自带 “A 不超过1天” 前缀时去掉重复标签
                prefix = re.match(r"^([A-M])\s+(.+)$", choice)
                if prefix:
                    label, text = prefix.group(1), prefix.group(2)
                question["options"].append({"label": label, "text": text})

    return "\n".join(note), questions


def parse_answers(lines, test_id):
    answers = list(ANSWER_PREFIX_OVERRIDES.get(test_id, []))
    for line in lines:
        text = line.strip()
        if not text:
            continue
        if text.startswith("答案") and len(text) <= 6:
            continue
        answers.append(text)
    return answers


def split_embedded_options(questions):
    """选项文字里若粘进了下一个选项（如 “……等地方E.尽量……”），拆成独立选项。"""
    for question in questions:
        index = 0
        while index < len(question["options"]):
            option = question["options"][index]
            if option["label"] < "M":
                following = chr(ord(option["label"]) + 1)
                match = re.search(r"(?<=[^\s])%s[.、．]\s*(\S.*)$" % following, option["text"])
                if match:
                    head = option["text"][:match.start()].rstrip()
                    if head:
                        option["text"] = head
                        question["options"].insert(index + 1, {
                            "label": following,
                            "text": match.group(1).strip(),
                        })
            index += 1


def polish_answers(test_id, answers, option_count):
    """修正书里答案段落的标签排版（缺空格、漏标签、粘在一段）。"""
    answers = list(answers)
    if test_id == 21:
        answers = ["E " + text[2:] if text.startswith("D 请学会与孤单共处") else text
                   for text in answers]
    if test_id == 36:
        fixed = []
        for text in answers:
            match = re.search(r"D(?=野心指数)", text)
            if match:
                fixed.append(text[:match.start()].rstrip())
                fixed.append("D " + text[match.start() + 1:].strip())
            else:
                fixed.append(text)
        answers = fixed
    labeled = any(re.match(r"^[A-M](?:[\s.、．：:]|型)", text) for text in answers)
    if not labeled and option_count >= 2 and len(answers) == option_count:
        answers = ["%s %s" % (chr(ord("A") + index), text) for index, text in enumerate(answers)]
    return [re.sub(r"^([A-M])(?!(?:型))(?=[\u4e00-\u9fff“])", r"\1 ", text) for text in answers]


def build():
    epub = next(name for name in os.listdir(HERE) if name.lower().endswith(".epub"))
    chapters = []
    with zipfile.ZipFile(os.path.join(HERE, epub)) as archive:
        for filename in CHAPTER_FILES:
            heading, paragraphs = read_paragraphs(archive, filename)
            name, full_title, description, raw_tests = split_chapter(heading, paragraphs)
            tests = []
            for raw in raw_tests:
                q_lines = raw["q"]
                drop = TRAILING_Q_DROP.get(raw["id"])
                if drop:
                    assert all("分" in line or "题" in line for line in q_lines[-drop:]), raw["id"]
                    q_lines = q_lines[:-drop]
                note, questions = parse_question_block(q_lines, raw["id"])
                split_embedded_options(questions)
                series = len(questions) > 1
                if series and raw["id"] not in BRANCH_TESTS:
                    for number, question in enumerate(questions, 1):
                        question["number"] = number
                answers = polish_answers(raw["id"], parse_answers(raw["a"], raw["id"]),
                                         len(questions[0]["options"]) if questions else 0)
                entry = {
                    "id": raw["id"],
                    "title": raw["title"],
                    "note": note,
                    "questions": questions,
                    "answers": answers,
                }
                if series:
                    entry["branch"] = raw["id"] in BRANCH_TESTS
                    entry["hint"] = (
                        "请记下每题所选答案，方便最后对照评分"
                        if raw["id"] not in BRANCH_TESTS
                        else "按箭头跳到对应题号，记下最终结果"
                    )
                tests.append(entry)
            chapters.append({
                "name": name,
                "title": full_title,
                "description": description,
                "tests": tests,
            })
    return {"source": epub, "chapters": chapters}


def report(data):
    problems = []
    total = 0
    for chapter in data["chapters"]:
        for test in chapter["tests"]:
            total += 1
            tid = test["id"]
            if not test["title"]:
                problems.append((tid, "缺少标题"))
            if not test["questions"]:
                problems.append((tid, "缺少问题"))
            if not test["answers"]:
                problems.append((tid, "缺少答案"))
            for qi, question in enumerate(test["questions"], 1):
                if not question["text"]:
                    problems.append((tid, "第%d问题干为空" % qi))
                labels = [option["label"] for option in question["options"]]
                expected = [chr(ord("A") + i) for i in range(len(labels))]
                if labels != expected:
                    problems.append((tid, "第%d问选项标签异常 %s" % (qi, labels)))
                if len(labels) < 2:
                    problems.append((tid, "第%d问选项不足 %r" % (qi, question["text"][:24])))
                for option in question["options"]:
                    if not option["text"]:
                        problems.append((tid, "第%d问有空选项" % qi))
            for text in test["answers"]:
                if "[U]" in text or "[B]" in text or "<" in text:
                    problems.append((tid, "答案含残留标记"))
    print("章节数:", len(data["chapters"]), "测试数:", total)
    for chapter in data["chapters"]:
        tests = chapter["tests"]
        ids = [t["id"] for t in tests]
        series = sum(1 for t in tests if "hint" in t)
        print("  %-8s %3d 题（%d~%d，系列题 %d）" % (chapter["name"], len(tests), ids[0], ids[-1], series))
    print("问题数:", len(problems))
    for item in problems[:80]:
        print("  ", item)
    return problems


def main():
    data = build()
    problems = report(data)
    with open(OUTPUT, "w", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, separators=(",", ":"))
    print("已写入", OUTPUT, os.path.getsize(OUTPUT), "字节")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
