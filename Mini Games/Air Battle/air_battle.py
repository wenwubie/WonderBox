"""竖屏空战射击：K1 左移、K2 右移（单击走一步、长按连续走），K3 返回。

玩家飞机固定在屏幕下方只能左右移动，自动持续开火；敌机从上方俯冲而下，
击落得分、撞机或被击中则损失生命。生命耗尽结束。击落敌机有概率掉落
原版降落伞道具（回血 / 速射 / 散射 / 护盾），接住可临时增强火力或保命。
敌机还原原版 Construct 2 的 Sine 行为：整体匀速向下俯冲，部分机型同时
做轻微水平正弦摆动（不会横向追逐玩家），enemy1 机型原版没有 Sine、直线下落。

按键说明：
  - 键盘 1/2/3 与方向键、真机 GPIO 三个物理按键走 K1/K2/K3 的按下/松开路径，
    按下立即走一步，按住按固定间隔连续左右移动，松开即停；
  - 电脑模拟窗口里底部三个页脚按钮可鼠标按住/点击（左 K1 / 中 K2 / 右 K3），
    屏幕下方 1/4 为命中区，上半屏点任意处等同 K1。鼠标按住同样连续移动，
    每帧再用 pygame.mouse.get_pressed() 兜底校验，即使松开事件丢失（如拖出
    窗口外松开）也不会卡在"按下"状态让飞机一直移动。

标题页按原版 35-空战 的显示方式：用 Spritefont2 位图字体（loadingfont.png）
显示 "HIGH SCORE:xxx" / "LAST SCORE:xxx"（原版世界坐标 360,1055 与 360,1120），
最高分与上局得分落盘到 best_score.json —— 等价原版 WebStorage 的 HighScore 键，
每局结束更新 LAST SCORE，破纪录才更新 HIGH SCORE。
"""

import importlib
import json
import math
import os
import random
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(BASE_DIR))
ASSET_DIR = os.path.join(BASE_DIR, "assets")
MEDIA_DIR = os.path.join(BASE_DIR, "media")
BEST_RECORD_PATH = os.path.join(BASE_DIR, "best_score.json")
sys.path.insert(0, ROOT_DIR)

from common import audio as audio_output
from common import spi_lcd
from common.button_input import GPIOButtons

import pygame


# 逻辑画布（与原 Construct 2 工程 720x1280 一致）
WORLD_W = 720
WORLD_H = 1280

PLAYER_Y = 1120
PLAYER_W = 132
PLAYER_H = 132
PLAYER_MARGIN = 24
STEP_X = 44
MOVE_INTERVAL = 0.14  # 长按连续左右移动的间隔

BULLET_W = 30
BULLET_H = 60
BULLET_SPEED = 780
FIRE_INTERVAL = 0.34

ENEMY_IMAGES = ("enemy1-sheet0.png", "enemy2-sheet0.png", "enemy3-sheet0.png",
				"enemy4-sheet0.png", "enemy5-sheet0.png", "enemy6-sheet0.png")
ENEMY_W = 108
ENEMY_H = 108
ENEMY_SPAWN_INTERVAL = 0.95
ENEMY_SPEED = 200

# 原版敌机行为：用 Chrome CDP 读取 35-空战/c2runtime.js 里真实运行的
# Sine 实例参数得到 —— movement=0（水平）、wave=0（正弦）、period=1~2 秒、
# mag=10~15 世界像素；enemy1 原版没有 Sine，纯直线下落，其余机型带摆动。
# 也就是说原版敌机的主运动是从上往下俯冲，只是"轻微飘"，不会横向追玩家。
# 原版幅度在 720 宽画布上仅 10~15 像素（240 宽小屏约 3~5 像素），这里乘 2
# 便于小屏看清；周期与机型差异保持和原版一致。
ENEMY_SWAY = (
	None,          # enemy1：原版无 Sine，直线下落
	(20.0, 2.0),   # enemy2：period 2s
	(20.0, 1.0),   # enemy3：period 1s
	(20.0, 1.0),   # enemy4：period 1s
	(20.0, 2.0),   # enemy5：period 2s
	(30.0, 1.0),   # enemy6：period 1s、幅度略大
)

LIVES = 3
INVULN_SECONDS = 1.2

# ---- 掉落道具：沿用原版 4 个降落伞贴图与 addammo/addfuel/life/points 音效 ----
POWERUP_IMAGES = {
	"life": "addlife-sheet0.png",
	"ammo": "addammo-sheet0.png",
	"rocket": "addrocket-sheet0.png",
	"fuel": "addfuel-sheet0.png",
}
POWERUP_WEIGHTS = (("ammo", 30), ("fuel", 30), ("rocket", 25), ("life", 15))
POWERUP_DROP_CHANCE = 0.28        # 每次击落敌机的掉落概率
POWERUP_GUARANTEE_SECONDS = 12.0  # 久未掉落则下次击落必掉，避免全程空手
POWERUP_MAX_ON_SCREEN = 3         # 同屏上限，防止画面堆叠
POWERUP_FALL_SPEED = 135           # 比敌机慢，留出走位接道具的时间
POWERUP_SWAY_AMPLITUDE = 34        # 还原原版 Sine 行为的左右摆动
POWERUP_SWAY_PERIOD = 1.6
POWERUP_SCORE = 20
POWERUP_PICK_RANGE_X = 78
POWERUP_PICK_RANGE_Y = 80
BUFF_SECONDS = {"ammo": 8.0, "rocket": 8.0, "fuel": 6.0}
BUFF_LABELS = {"ammo": "速射", "rocket": "散射", "fuel": "护盾"}
POWERUP_SOUND = {"life": "life", "ammo": "addammo",
				 "rocket": "points", "fuel": "addfuel"}

PAPER = (255, 248, 224)
INK = (38, 54, 70)
GOLD = (255, 198, 69)
SKY = (96, 172, 208)

# 原版没有 addrocket 音效，火箭道具改用 points 提示；其余文件都在 media/。
AIR_SOUNDS = ("button", "rocket", "explosion1", "explosion2", "explosion3",
			  "life", "points", "addammo", "addfuel")
AIR_MUSIC = "gamemusic"

# 原版 35-空战 标题页的 Spritefont2：loadingfont.png 是 512x512 的 8x8 字符
# 网格（每格 64px），字符集顺序与 c2runtime.js 里的定义一致；HIGH SCORE 行
# 字距 -28、LAST SCORE 行字距 -24（见原版实例 [360,1055,704,64] / [360,1120,640,64]）。
SPRITE_FONT_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.,:;?!-~&()\\/+=$<>^%*{}[]▲▼✔"
SPRITE_FONT_CELL = 64
SPRITE_FONT_COLS = 8
SPRITE_FONT_IMAGE = "loadingfont.png"


def load_score_record(path=None):
	"""读最高分 / 上局得分；文件缺失、损坏或不可读时按 0 处理。

	等价原版 WebStorage 的 LocalValue("HighScore")：没有记录就是 0。
	"""
	path = path or BEST_RECORD_PATH
	try:
		with open(path, "r", encoding="utf-8") as source:
			data = json.load(source)
		if not isinstance(data, dict):
			return 0, 0

		def read(key):
			try:
				return max(0, int(data.get(key, 0)))
			except (ValueError, TypeError, OverflowError):
				return 0

		return read("high_score"), read("last_score")
	except (OSError, ValueError, TypeError, OverflowError):
		return 0, 0


def save_score_record(high_score, last_score, path=None):
	"""原子写入最高分 / 上局得分；写失败返回 False，不影响游戏继续运行。"""
	path = path or BEST_RECORD_PATH
	temporary_path = path + ".tmp"
	try:
		with open(temporary_path, "w", encoding="utf-8") as destination:
			json.dump({"high_score": max(0, int(high_score)),
					   "last_score": max(0, int(last_score))}, destination)
		os.replace(temporary_path, path)
		return True
	except (OSError, ValueError, TypeError, OverflowError):
		try:
			os.remove(temporary_path)
		except OSError:
			pass
		return False


def record_game_over(game):
	"""一局结束时更新并落盘记录（纯逻辑，便于测试）。

	原版每局都写 LAST SCORE，破纪录时才更新 HIGH SCORE。
	"""
	game.last_score = game.score
	game.new_record = game.score > game.high_score
	if game.new_record:
		game.high_score = game.score
	if not save_score_record(game.high_score, game.last_score):
		print("最高分记录保存失败。")


def create_audio():
	"""用通用音频层创建空战音源，背景乐流式播放以加快启动。"""
	return audio_output.GameAudio(MEDIA_DIR, sounds=AIR_SOUNDS,
								  music=AIR_MUSIC, stream_music=True)


def present_frame(screen):
	if spi_lcd.is_simulate():
		window = pygame.display.get_surface()
		pygame.transform.scale(screen, window.get_size(), window)
		pygame.display.flip()
	else:
		spi_lcd.present()


class AirBattleGame:
	"""纯逻辑层：飞机只做左右移动，开火/敌机/碰撞都在这里。"""

	def __init__(self, rng=None, on_event=None, high_score=0, last_score=0):
		self.rng = rng or random.Random()
		self.on_event = on_event or (lambda name: None)
		self.state = "title"
		self.score = 0
		# 标题页展示的纪录，跨局保留（不随 start() 清零）
		self.high_score = max(0, int(high_score))
		self.last_score = max(0, int(last_score))
		self.new_record = False
		self.lives = LIVES
		self.player_x = WORLD_W / 2
		self.invuln = 0.0
		self.bullets = []
		self.enemies = []
		self.blasts = []
		self.fire_timer = 0.0
		self.spawn_timer = 0.0
		self.elapsed = 0.0
		self.powerups = []      # 场上正在下落的道具
		self.buffs = {"ammo": 0.0, "rocket": 0.0, "fuel": 0.0}
		self.floaters = []      # 拾取时上浮的提示文字
		self.since_drop = 0.0   # 距上次掉落的时间，用于保底

	def emit(self, name):
		self.on_event(name)

	def start(self):
		self.score = 0
		self.new_record = False
		self.lives = LIVES
		self.player_x = WORLD_W / 2
		self.invuln = 0.0
		self.bullets = []
		self.enemies = []
		self.blasts = []
		self.fire_timer = 0.0
		self.spawn_timer = 0.6
		self.elapsed = 0.0
		self.powerups = []
		self.buffs = {"ammo": 0.0, "rocket": 0.0, "fuel": 0.0}
		self.floaters = []
		self.since_drop = 0.0
		self.state = "playing"
		self.emit("button")

	def handle(self, name):
		"""K1/K2：标题/结束时 K1 开始，游戏中左右移动。"""
		if name not in ("K1", "K2"):
			return False
		if self.state in ("title", "game_over"):
			if name == "K1":
				self.start()
			return True
		if self.state != "playing":
			return True
		delta = -STEP_X if name == "K1" else STEP_X
		left = PLAYER_MARGIN + PLAYER_W / 2
		right = WORLD_W - PLAYER_MARGIN - PLAYER_W / 2
		self.player_x = max(left, min(right, self.player_x + delta))
		return True

	def update(self, dt):
		dt = max(0.0, min(dt, 0.1))
		if self.state != "playing":
			return
		self.elapsed += dt
		self.since_drop += dt
		if self.invuln > 0.0:
			self.invuln = max(0.0, self.invuln - dt)
		for name in self.buffs:
			if self.buffs[name] > 0.0:
				self.buffs[name] = max(0.0, self.buffs[name] - dt)

		# 开火：速射让间隔减半，散射一次打出三发
		interval = FIRE_INTERVAL * (0.5 if self.buffs["ammo"] > 0.0 else 1.0)
		self.fire_timer += dt
		while self.fire_timer >= interval:
			self.fire_timer -= interval
			y = PLAYER_Y - PLAYER_H / 2
			offsets = (-30, 0, 30) if self.buffs["rocket"] > 0.0 else (0,)
			for offset in offsets:
				self.bullets.append({"x": self.player_x + offset, "y": y})
			self.emit("rocket")

		self.spawn_timer += dt
		while self.spawn_timer >= ENEMY_SPAWN_INTERVAL:
			self.spawn_timer -= ENEMY_SPAWN_INTERVAL
			variant = self.rng.randrange(len(ENEMY_IMAGES))
			base_x = self.rng.uniform(ENEMY_W / 2 + 8, WORLD_W - ENEMY_W / 2 - 8)
			amp, period = ENEMY_SWAY[variant] or (0.0, 0.0)
			self.enemies.append({
				"x": base_x,
				"base_x": base_x,
				"y": -ENEMY_H / 2,
				"speed": ENEMY_SPEED * self.rng.uniform(0.8, 1.5),
				"variant": variant,
				"t": 0.0,
				"sway_amp": amp,
				"sway_rate": (2.0 * math.pi / period) if period else 0.0,
				"sway_phase": self.rng.uniform(0.0, 2.0 * math.pi) if amp else 0.0,
			})

		for bullet in self.bullets:
			bullet["y"] -= BULLET_SPEED * dt
		self.bullets = [b for b in self.bullets if b["y"] > -BULLET_H]

		for enemy in self.enemies:
			enemy["y"] += enemy["speed"] * dt
			# 原版 Sine 行为：整体向下俯冲的同时轻微水平摆动，x 围绕生成点浮动。
			if enemy["sway_amp"] > 0.0:
				enemy["t"] += dt
				enemy["x"] = enemy["base_x"] + enemy["sway_amp"] * math.sin(
					enemy["sway_phase"] + enemy["sway_rate"] * enemy["t"])

		# 子弹命中判定
		remaining = []
		for enemy in self.enemies:
			hit = None
			for bullet in self.bullets:
				if (abs(bullet["x"] - enemy["x"]) < ENEMY_W * 0.36
						and abs(bullet["y"] - enemy["y"]) < ENEMY_H * 0.42):
					hit = bullet
					break
			if hit is not None:
				self.bullets.remove(hit)
				self.blasts.append({"x": enemy["x"], "y": enemy["y"], "age": 0.0})
				self.score += 10
				self.emit("explosion1")
				self.emit("points")
				# 击落敌机有概率掉落道具；久未掉落则下次击落必掉
				if self.rng.random() < POWERUP_DROP_CHANCE \
						or self.since_drop >= POWERUP_GUARANTEE_SECONDS:
					self.drop_powerup(enemy["x"], enemy["y"])
			else:
				remaining.append(enemy)
		self.enemies = remaining

		# 敌机撞到玩家 / 越过底线（护盾期间撞机反而炸掉敌机并加分）
		for enemy in list(self.enemies):
			if self.invuln <= 0.0 and abs(enemy["x"] - self.player_x) < ENEMY_W * 0.40 + PLAYER_W * 0.30 \
					and abs(enemy["y"] - PLAYER_Y) < ENEMY_H * 0.40 + PLAYER_H * 0.28:
				self.enemies.remove(enemy)
				if self.buffs["fuel"] > 0.0:
					self.blasts.append({"x": enemy["x"], "y": enemy["y"], "age": 0.0})
					self.score += 10
					self.emit("explosion1")
				else:
					self.hit_player()
			elif enemy["y"] > WORLD_H + ENEMY_H / 2:
				self.enemies.remove(enemy)

		# 道具缓慢下落 + 左右摆动（还原原版 Sine 行为），飞机接住即生效
		for item in list(self.powerups):
			item["t"] += dt
			item["y"] += POWERUP_FALL_SPEED * dt
			item["x"] = item["base_x"] + math.sin(
				item["t"] * 2 * math.pi / POWERUP_SWAY_PERIOD) * POWERUP_SWAY_AMPLITUDE
			if abs(item["x"] - self.player_x) < POWERUP_PICK_RANGE_X \
					and abs(item["y"] - PLAYER_Y) < POWERUP_PICK_RANGE_Y:
				self.powerups.remove(item)
				self.collect_powerup(item)
			elif item["y"] > WORLD_H + 60:
				self.powerups.remove(item)

		for blast in self.blasts:
			blast["age"] += dt
		self.blasts = [b for b in self.blasts if b["age"] < 0.5]

		for floater in self.floaters:
			floater["age"] += dt
		self.floaters = [f for f in self.floaters if f["age"] < 0.9]

	def drop_powerup(self, x, y):
		"""击落敌机后按权重掉一个降落伞道具，同屏数量与节奏都做限制。"""
		if len(self.powerups) >= POWERUP_MAX_ON_SCREEN:
			return
		kinds = [kind for kind, _ in POWERUP_WEIGHTS]
		weights = [weight for _, weight in POWERUP_WEIGHTS]
		kind = self.rng.choices(kinds, weights=weights, k=1)[0]
		base_x = max(48.0, min(WORLD_W - 48.0, x))
		self.powerups.append({
			"kind": kind,
			"base_x": base_x,
			"x": base_x,
			"y": max(-40.0, y),
			"t": self.rng.uniform(0.0, POWERUP_SWAY_PERIOD),
		})
		self.since_drop = 0.0

	def collect_powerup(self, item):
		"""飞机接住道具：加分、生效、飘字提示、播放对应音效。"""
		kind = item["kind"]
		bonus = 0
		if kind == "life":
			if self.lives < LIVES:
				self.lives += 1
				label = "+1 命"
			else:
				label = "生命已满"
				bonus = 30
		elif kind == "ammo":
			self.buffs["ammo"] = BUFF_SECONDS["ammo"]
			label = "速射！"
		elif kind == "rocket":
			self.buffs["rocket"] = BUFF_SECONDS["rocket"]
			label = "散射！"
		else:
			self.buffs["fuel"] = BUFF_SECONDS["fuel"]
			label = "护盾！"
		self.score += POWERUP_SCORE + bonus
		self.floaters.append({
			# 拾取点就在飞机附近，飘字起点再上移一段，
			# 避免横屏压扁后文字压在飞机高亮圆环上。
			"x": item["x"], "y": min(item["y"], PLAYER_Y - 250), "age": 0.0,
			"text": "%s +%d" % (label, POWERUP_SCORE + bonus),
		})
		self.emit(POWERUP_SOUND[kind])

	def hit_player(self):
		self.lives -= 1
		self.invuln = INVULN_SECONDS
		self.emit("explosion2")
		if self.lives <= 0:
			self.state = "game_over"
			self.emit("addfuel")


class AirBattleDisplay:
	"""显示层：以 720x1280 逻辑坐标绘制，缩放时裁掉精灵透明留白以保证清晰。"""

	def __init__(self, screen):
		self.screen = screen
		self.width, self.height = screen.get_size()
		self.sx = self.width / WORLD_W
		self.sy = self.height / WORLD_H
		# 真机/模拟屏只有 240x320，字体必须按像素给足，否则糊成一团。
		self.title_font = self.load_font(28 if self.height > self.width else 24)
		self.hud_font = self.load_font(max(14, round(24 * self.sy)))
		self.tip_font = self.load_font(max(12, round(19 * self.sy)))
		# 背景源图 2048x2048，但有效内容只到 (1443,1281)，且是左右两块场景。
		# 直接取左半 1024 宽会带下半透明区 + 把雪地场景拉伸变形，
		# 这里取左块 720x1280 的有效场景，等比铺满屏幕（cover，不留白）。
		source = self.load_image("background1-sheet0.png")
		scene = source.subsurface((0, 0, 720, 1280)).copy()
		self.background = self.scale_cover(scene, (self.width, self.height))
		self.bg_offset = 0.0
		self.logo = self.crop(self.load_image("gamelogo-sheet0.png"))
		self.play_button = self.crop(self.load_image("btnplay-sheet0.png"))
		self.restart_button = self.crop(self.load_image("btnrestart-sheet0.png"))
		self.player = self.crop(self.load_image("player-sheet0.png"))
		self.bullet = self.load_image("bullet-sheet0.png")
		self.enemies = [self.crop(self.load_image(name)) for name in ENEMY_IMAGES]
		self.powerups = {kind: self.crop(self.load_image(name))
						 for kind, name in POWERUP_IMAGES.items()}
		self.explosion = self.load_image("explosion-sheet0.png")
		self.explosion_frames = [self.explosion.subsurface((col * 128, row * 128, 128, 128)).copy()
								 for row in range(2) for col in range(2)]
		# 原版标题页的黄色描边位图字体（8x8 字符网格），预切好避免每帧 subsurface
		self.font_sheet = self.load_image(SPRITE_FONT_IMAGE)
		self.font_glyphs = tuple(
			self.font_sheet.subsurface(
				((index % SPRITE_FONT_COLS) * SPRITE_FONT_CELL,
				 (index // SPRITE_FONT_COLS) * SPRITE_FONT_CELL,
				 SPRITE_FONT_CELL, SPRITE_FONT_CELL)).copy()
			for index in range(len(SPRITE_FONT_CHARS)))
		self.sprite_cache = {}
		# 模拟窗口底部三个页脚按钮的命中区（与交通赛车、启动器一致）
		self.tip_buttons = tip_button_rects(self.width, self.height)

	def load_font(self, size):
		try:
			return spi_lcd.load_font(size)
		except RuntimeError:
			return pygame.font.Font(None, size)

	def load_image(self, name):
		return pygame.image.load(os.path.join(ASSET_DIR, name)).convert_alpha()

	def crop(self, image):
		"""裁掉精灵四周的透明留白，避免缩放后主体变得又小又糊。"""
		rect = image.get_bounding_rect()
		return image.subsurface(rect).copy() if rect.width and rect.height else image

	def scale_cover(self, image, size):
		"""等比缩放铺满目标尺寸（居中裁切），保证不变形且无空白。"""
		iw, ih = image.get_size()
		tw, th = size
		scale = max(tw / iw, th / ih)
		scaled = pygame.transform.smoothscale(
			image, (max(1, round(iw * scale)), max(1, round(ih * scale))))
		x = (scaled.get_width() - tw) // 2
		y = (scaled.get_height() - th) // 2
		return scaled.subsurface((x, y, tw, th)).copy()

	def sprite(self, image, key, width, height=None):
		"""按目标宽度等比缩放精灵并缓存，避免每帧重复缩放。"""
		if height is None:
			height = max(1, round(width * image.get_height() / image.get_width()))
		cache_key = (key, width, height)
		scaled = self.sprite_cache.get(cache_key)
		if scaled is None:
			scaled = pygame.transform.smoothscale(image, (max(1, width), max(1, height)))
			self.sprite_cache[cache_key] = scaled
		return scaled

	def px(self, value):
		return int(round(value * self.sx))

	def py(self, value):
		return int(round(value * self.sy))

	def text(self, value, font, color, center, outline=None):
		image = font.render(value, True, color)
		rect = image.get_rect(center=center)
		if outline:
			# 底部提示文字会挨着飞机高亮圆环，加深色描边保证清晰
			self.screen.blit(font.render(value, True, outline), rect.move(1, 1))
		self.screen.blit(image, rect)

	def draw_background(self, dt, animate):
		# 背景已等比铺满，滚动时必须画三块（上一块/当前块/下一块），
		# 否则向下滚动时顶部会露出未覆盖区域，出现花屏。
		if animate:
			self.bg_offset = (self.bg_offset + 70 * dt) % self.height
		offset = int(self.bg_offset) - self.height
		self.screen.blit(self.background, (0, offset))
		self.screen.blit(self.background, (0, offset + self.height))
		self.screen.blit(self.background, (0, offset + 2 * self.height))

	def draw_sprite_font(self, value, center, char_h, spacing=-28):
		"""用原版 loadingfont.png 位图字体绘制大写英文分数行。

		原版 Spritefont2 的字符格 64px、8x8 图集，HIGH SCORE 行字距 -28、
		LAST SCORE 行字距 -24；字符集里没有空格，按一个字符步长留白即可。
		字符本身自带黄色描边与阴影，不需要额外描边。
		"""
		scale = char_h / SPRITE_FONT_CELL
		cell = max(1, round(SPRITE_FONT_CELL * scale))
		step = (SPRITE_FONT_CELL + spacing) * scale
		total = (len(value) - 1) * step + cell if value else cell
		left = center[0] - total / 2
		top = center[1] - cell / 2
		for index, char in enumerate(value.upper()):
			position = SPRITE_FONT_CHARS.find(char)
			if position < 0:
				continue
			image = self.sprite(self.font_glyphs[position],
								("font", position, cell), cell)
			self.screen.blit(image, (round(left + index * step), round(top)))

	def draw_title(self, game, now):
		self.draw_background(0.0, False)
		# 原版 StartMenu 只有 logo、播放按钮、两行位图分数与底部三个圆按钮，
		# 标题页没有文字说明。这里照搬它的纵向比例（原版分数行 y=1055/1120，
		# 即画布 0.82/0.88），按屏幕高度排布并限制 logo/按钮尺寸，让
		# 240x320 与 320x240 小屏都不重叠。按键说明由底部页脚提示承载。
		h = self.height
		logo_h = h * 0.34
		logo_w = min(self.width - 24, self.px(680),
					 round(logo_h * self.logo.get_width() / self.logo.get_height()))
		logo = self.sprite(self.logo, "logo", max(1, logo_w))
		self.screen.blit(logo, logo.get_rect(center=(self.width // 2, round(h * 0.22))))

		play_h = h * 0.26
		play_w = min(self.px(280), round(
			play_h * self.play_button.get_width() / self.play_button.get_height()))
		button = self.sprite(self.play_button, "play", max(1, play_w))
		self.screen.blit(button, button.get_rect(
			center=(self.width // 2, round(h * 0.64))))

		# 原版用 Spritefont2 显示 "HIGH SCORE:xxx" / "LAST SCORE:xxx"，
		# 这里照搬文案、字体图集与字距，只是把数值换成当前纪录。
		high_h = max(10, round(h * 0.055))
		last_h = max(8, round(high_h * 0.75))
		self.draw_sprite_font("HIGH SCORE:%d" % game.high_score,
							  (self.width // 2, round(h * 0.82)), high_h, -28)
		self.draw_sprite_font("LAST SCORE:%d" % game.last_score,
							  (self.width // 2, round(h * 0.885)), last_h, -24)

	def draw_units(self, game, now):
		bullet_w = max(5, self.px(BULLET_W * 0.72))
		bullet_img = self.sprite(self.bullet, "bullet", bullet_w)
		for bullet in game.bullets:
			self.screen.blit(bullet_img, (self.px(bullet["x"]) - bullet_w // 2,
										 self.py(bullet["y"]) - bullet_img.get_height() // 2))

		for variant, image in enumerate(self.enemies):
			sprite = self.sprite(image, "enemy%d" % variant, max(12, self.px(ENEMY_W)))
			for enemy in game.enemies:
				if enemy["variant"] != variant:
					continue
				self.screen.blit(sprite, (self.px(enemy["x"]) - sprite.get_width() // 2,
										 self.py(enemy["y"]) - sprite.get_height() // 2))

		for blast in game.blasts:
			frame = self.explosion_frames[min(3, int(blast["age"] / 0.5 * 4))]
			size = max(14, self.px(150))
			image = self.sprite(frame, "blast%d" % min(3, int(blast["age"] / 0.5 * 4)), size)
			self.screen.blit(image, (self.px(blast["x"]) - size // 2,
									 self.py(blast["y"]) - size // 2))

		# 掉落道具：原版 4 个降落伞贴图，画在敌机之后、飞机之前
		for item in game.powerups:
			image = self.sprite(self.powerups[item["kind"]],
								"powerup_" + item["kind"], max(16, self.px(80)))
			self.screen.blit(image, (self.px(item["x"]) - image.get_width() // 2,
									 self.py(item["y"]) - image.get_height() // 2))

		if game.invuln <= 0.0 or int(now * 10) % 2 == 0:
			size = max(18, self.px(PLAYER_W * 0.82))
			player = self.sprite(self.player, "player", size)
			px = self.px(game.player_x)
			py = self.py(PLAYER_Y)
			# 浅色飞机在浅色背景上不易分辨，加一个高亮圆环和底座标识。
			radius = max(size, player.get_height()) // 2 + 4
			if game.buffs["fuel"] > 0.0:
				# 护盾生效时外圈再套一层浅蓝光环，提醒当前免伤
				pygame.draw.circle(self.screen, (120, 220, 255), (px, py), radius + 6, 2)
			pygame.draw.circle(self.screen, (255, 226, 92), (px, py), radius, 2)
			pygame.draw.circle(self.screen, (28, 44, 58), (px, py), radius + 2, 1)
			self.screen.blit(player, (px - size // 2, py - player.get_height() // 2))

	def draw_hud(self, game):
		pad = max(8, self.px(20))
		y = self.py(38)
		score_text = "得分 %d" % game.score
		self.text(score_text, self.hud_font, PAPER,
				  (pad + self.hud_font.size(score_text)[0] // 2, y))
		# 用绘制的心形代替字体符号（小字体下 ♥ 会显示成方框）。
		heart_w = max(10, self.px(26))
		gap = max(3, self.px(8))
		x = self.width - pad - (heart_w * 3 + gap * 2)
		for index in range(3):
			self.draw_heart(x + index * (heart_w + gap) + heart_w // 2,
							y, heart_w, index < game.lives)

	def draw_heart(self, cx, cy, size, filled):
		half = size / 2.0
		points = [(cx, cy + half * 0.85),
				  (cx - half, cy - half * 0.25),
				  (cx - half * 0.55, cy - half * 0.85),
				  (cx, cy - half * 0.42),
				  (cx + half * 0.55, cy - half * 0.85),
				  (cx + half, cy - half * 0.25)]
		pygame.draw.polygon(self.screen, (238, 92, 96) if filled else (90, 96, 94), points)

	def draw_buffs(self, game):
		"""顶部第二行显示生效中的临时增益，与得分/生命那一行错开避免重叠。"""
		active = [(name, left) for name, left in game.buffs.items() if left > 0.0]
		if not active:
			return
		label = " · ".join("%s %ds" % (BUFF_LABELS[name], int(left) + 1)
						  for name, left in active)
		self.text(label, self.tip_font, GOLD, (self.width // 2, self.py(120)), INK)

	def draw_floaters(self, game):
		"""拾取道具时向上飘并淡出的得分/效果提示。"""
		for floater in game.floaters:
			alpha = max(0, int(255 * (1.0 - floater["age"] / 0.9)))
			image = self.hud_font.render(floater["text"], True, GOLD)
			image.set_alpha(alpha)
			y = floater["y"] - floater["age"] * 90
			rect = image.get_rect(center=(self.px(floater["x"]), self.py(y)))
			outline = self.hud_font.render(floater["text"], True, INK)
			outline.set_alpha(alpha)
			self.screen.blit(outline, rect.move(1, 1))
			self.screen.blit(image, rect)

	def draw(self, game, now, dt):
		if game.state == "title":
			self.draw_title(game, now)
			return
		self.draw_background(dt, True)
		self.draw_units(game, now)
		self.draw_floaters(game)
		self.draw_hud(game)
		self.draw_buffs(game)
		if game.state == "game_over":
			box = pygame.Surface((self.width, max(1, self.py(240))), pygame.SRCALPHA)
			box.fill((16, 42, 60, 255))   # 不透明，避免透出底层岛屿/敌机造成杂乱
			self.screen.blit(box, (0, self.height // 2 - box.get_height() // 2))
			center_y = self.height // 2
			self.text("游戏结束", self.title_font, PAPER, (self.width // 2, center_y - self.py(34)))
			self.text("得分 %d · K1 重来" % game.score, self.hud_font, GOLD,
					  (self.width // 2, center_y + self.py(34)))

	def draw_hints(self, game):
		"""底部三段按键提示，分别居中落在 tip_button_rects 的三个命中区里。

		"看到的标签"与"点到的按键"严格一致（左 K1 / 中 K2 / 右 K3），
		避免早期版本点 K2/K3 都落到 K1 左移。
		"""
		# 尽量贴底：竖屏可与飞机高亮圆环拉开间隙，横屏只与圆环最底端
		# 细弧相切（横屏把竖屏内容压扁后飞机本来就靠近底边）。
		hint_y = self.height - max(8, self.tip_font.get_height() // 2 + 2)
		if game.state == "playing":
			labels = ("K1 左移", "K2 右移", "K3 返回")
		elif game.state == "title":
			labels = ("K1 开始", "", "K3 返回")
		else:
			labels = ("K1 重来", "", "K3 返回")
		for label, rect in zip(labels, self.tip_buttons):
			if label:
				self.text(label, self.tip_font, PAPER, (rect.centerx, hint_y), INK)


def tip_button_rects(width, height):
	"""底部三等分按键命中区，覆盖屏幕下方 1/4（与交通赛车/启动器一致）。

	模拟窗口里项目其它游戏都用底部页脚三按钮操作；早期版本把任何
	鼠标点击都当成 K1，导致"点 K2/K3 都是左移"。命中区放宽到屏幕
	下方 1/4，点击稍偏上也不会落空退回 K1；上半屏点击仍等同 K1。
	"""
	band = max(height // 4, 40)
	third = width // 3
	return (
		pygame.Rect(0, height - band, third, band),
		pygame.Rect(third, height - band, width - 2 * third, band),
		pygame.Rect(width - third, height - band, third, band),
	)


def key_action(event, button_rects=None):
	"""把 pygame 事件映射成动作。

	键盘走 K1_DOWN/K1_UP ... 配对；模拟窗口鼠标走 M_K1_DOWN/M_K2_DOWN
	加 M_UP，M_ 前缀用来区分来源，避免鼠标松开误清掉键盘的长按状态。
	两者都是"按下立即走一步、按住连续移动、松开停止"。点右 1/3 返回
	K3_DOWN 直接退出。
	"""
	if event.type == pygame.KEYDOWN:
		if getattr(event, "repeat", False):
			return None
		if event.key in (pygame.K_1, pygame.K_KP1, pygame.K_LEFT, pygame.K_SPACE):
			return "K1_DOWN"
		if event.key in (pygame.K_2, pygame.K_KP2, pygame.K_RIGHT):
			return "K2_DOWN"
		if event.key in (pygame.K_3, pygame.K_KP3, pygame.K_RETURN):
			return "K3_DOWN"
		if event.key in (pygame.K_ESCAPE, pygame.K_q, pygame.K_BACKSPACE):
			return "RETURN"
	if event.type == pygame.KEYUP:
		if event.key in (pygame.K_1, pygame.K_KP1, pygame.K_LEFT, pygame.K_SPACE):
			return "K1_UP"
		if event.key in (pygame.K_2, pygame.K_KP2, pygame.K_RIGHT):
			return "K2_UP"
	if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
		position = spi_lcd.mouse_position(event)
		name = "K1"
		if position is not None and button_rects is not None:
			for button, rect in zip(("K1", "K2", "K3"), button_rects):
				if rect.collidepoint(position):
					name = button
					break
		if name == "K3":
			return "K3_DOWN"
		return "M_" + name + "_DOWN"
	if event.type == pygame.MOUSEBUTTONUP and event.button == 1:
		return "M_UP"
	return None


class MoveInput:
	"""单击立即移动一步，按住按固定间隔连续移动。"""

	def __init__(self, interval=MOVE_INTERVAL):
		self.interval = interval
		self.down = {"K1": False, "K2": False}
		self.timer = {"K1": 0.0, "K2": 0.0}

	def press(self, name):
		if not self.down[name]:
			self.down[name] = True
			self.timer[name] = 0.0
			return True
		return False

	def release(self, name):
		self.down[name] = False
		self.timer[name] = 0.0

	def update(self, dt):
		steps = []
		for name in ("K1", "K2"):
			if not self.down[name]:
				continue
			self.timer[name] += dt
			while self.timer[name] >= self.interval:
				self.timer[name] -= self.interval
				steps.append(name)
		return steps


def _play_loop(screen, buttons, audio):
	display = AirBattleDisplay(screen)
	high_score, last_score = load_score_record()
	game = AirBattleGame(on_event=audio.play, high_score=high_score,
						 last_score=last_score)
	audio.start_music()
	move = MoveInput()
	mouse_hold = None      # 模拟窗口鼠标按住的键（"K1"/"K2"/None）
	mouse_timer = 0.0     # 鼠标长按连续移动计时
	clock = pygame.time.Clock()
	running = True
	print("空战已启动：K1 左移、K2 右移（按住连续移动），击落敌机掉道具，K3 返回。")

	while running:
		dt = clock.tick(30) / 1000.0
		if buttons is None:
			for event in pygame.event.get():
				if event.type == pygame.QUIT:
					running = False
					break
				# 模拟窗口：底部三个页脚按钮可鼠标按住/点击（与项目其它游戏一致）
				action = key_action(event, display.tip_buttons)
				# 标题/结算页中段没有独立功能，点它等同"K1 开始/重来"
				if action in ("K2_DOWN", "M_K2_DOWN") and game.state != "playing":
					action = action.replace("K2", "K1")
				# K3 按下即返回，不依赖长按判定（短按/长按都生效）。
				if action in ("K3_DOWN", "K3", "BACK", "RETURN"):
					running = False
					break
				if game.state in ("title", "game_over") and action in (
						"K1_DOWN", "K2_DOWN", "M_K1_DOWN", "M_K2_DOWN"):
					# 标题/结算页只负责开始/重来，不进入长按状态机，
					# 避免按住"开始"键后飞机自动一路左移。
					game.handle("K1")
				elif action == "M_UP":
					# 松开鼠标只结束鼠标长按，不影响键盘 K1/K2 的按下状态。
					mouse_hold = None
					mouse_timer = 0.0
				elif action in ("M_K1_DOWN", "M_K2_DOWN"):
					name = action[2:4]     # "K1" / "K2"
					mouse_hold = name
					mouse_timer = 0.0
					game.handle(name)     # 按下立即走一步，单击也有效
				elif action == "K1_DOWN":
					if move.press("K1"):
						game.handle("K1")
				elif action == "K1_UP":
					move.release("K1")
				elif action == "K2_DOWN":
					if move.press("K2"):
						game.handle("K2")
				elif action == "K2_UP":
					move.release("K2")
			if not running:
				break
			# 按住状态兜底：事件丢失时按实际按键/鼠标状态纠正，
			# 避免早期版本"松开事件被吞掉导致飞机一直移动"的问题。
			pressed = pygame.key.get_pressed()
			for name, keys in (
					("K1", (pygame.K_1, pygame.K_KP1, pygame.K_LEFT, pygame.K_SPACE)),
					("K2", (pygame.K_2, pygame.K_KP2, pygame.K_RIGHT))):
				if move.down[name] and not any(pressed[key] for key in keys):
					move.release(name)
			if mouse_hold and (not pygame.mouse.get_pressed()[0]
							   or not pygame.mouse.get_focused()):
				mouse_hold = None
				mouse_timer = 0.0
			# 鼠标按住按固定间隔连续移动；单击在按下时已走一步，
			# 所以短按也能看到飞机移动。
			if mouse_hold:
				mouse_timer += dt
				while mouse_timer >= move.interval:
					mouse_timer -= move.interval
					game.handle(mouse_hold)
			for name in move.update(dt):
				game.handle(name)
		else:
			actions = buttons.poll()
			if "K3" in actions or "QUIT" in actions:
				running = False
				break
			for name in ("K1", "K2"):
				is_down = buttons.states[name]["down"]
				if is_down and move.press(name):
					game.handle(name)
				elif not is_down and move.down[name]:
					move.release(name)
			for name in move.update(dt):
				game.handle(name)

		previous_state = game.state
		game.update(dt)
		# 进入结算的那一帧落盘：每局更新 LAST SCORE，破纪录才更新 HIGH SCORE
		if previous_state != "game_over" and game.state == "game_over":
			record_game_over(game)
		display.draw(game, pygame.time.get_ticks() / 1000.0, dt)
		display.draw_hints(game)
		present_frame(screen)


def main():
	audio_output.prepare()
	if spi_lcd.is_simulate():
		spi_lcd.WINDOW_SCALE = 2
		if "--landscape" in sys.argv:
			os.environ["POKEMON_PORTRAIT"] = "0"
		elif "--portrait" in sys.argv:
			os.environ["POKEMON_PORTRAIT"] = "1"
		os.environ.setdefault("POKEMON_PORTRAIT", "1")
	screen = spi_lcd.init()
	buttons = None
	audio = None
	try:
		if not spi_lcd.is_simulate():
			try:
				gpio = importlib.import_module("RPi.GPIO")
				buttons = GPIOButtons(gpio)
			except Exception as error:
				raise RuntimeError("GPIO 初始化失败，请检查 RPi.GPIO 和按键连接。") from error
		else:
			pygame.display.set_caption("空战")
		audio = create_audio()
		_play_loop(screen, buttons, audio)
	finally:
		if buttons is not None:
			buttons.cleanup()
		if audio is not None:
			audio.close()
		pygame.quit()


if __name__ == "__main__":
	main()
