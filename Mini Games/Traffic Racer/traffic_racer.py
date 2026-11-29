"""1:1 还原原版《交通赛车》：固定一屏过马路玩法。

原版是一个固定的 720x1280 场景（不滚动）：玩家小人在中央泥路上一步一步
向上走，穿过 4 条有车横向穿梭的公路，走到顶部自己的车即过关；撞车扣命，
3 条命耗尽游戏结束。K1 前进一步、K2 后退一步（只检测单击），K3 返回。
模拟窗口里底部三个页脚按钮也可鼠标点击（左 K1 / 中 K2 / 右 K3）。
撞车后先进入 1.3s 的 crashed 提示状态（红闪、旋转小人、剩余生命、倒计时
进度条，车流定格），动画结束才退回起点，避免玩家还没反应过来就被传送。

场景底图 scene.png 由 tools/bake_traffic_scene.py 生成：完全使用原版素材
（草地/沥青/斑马线/泥路/树/限速牌），把 4 条车道在竖直方向均匀拉开，
限速牌与方向箭头烘焙在车道上方草地，避免运行时重复绘制造成重叠。

玩法参数（720x1280 逻辑坐标系，参照原版实际运行截图 + data.js）：
  - 玩家起点 y=1140，每步 61px，走到顶部 y=150 过关（17 步）
  - 车速按车道分档 216~593 px/s，玩家约 179 px/s（车比人快）
  - 原版是"双向双车道马路"：一条马路含 2 条紧挨车道（间距 128、
    中间只有白线、无草地），两股车流方向相反；一屏 2 组，组间是大草地安全岛。
    车道中心 y：256/384（组 A，限速 130/60）、768/896（组 B，限速 20/80）
  - 撞车扣 1 命并退回起点，3 命耗尽游戏结束
"""

import importlib
import math
import os
import random
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(BASE_DIR))
ASSET_DIR = os.path.join(BASE_DIR, "assets")
MEDIA_DIR = os.path.join(BASE_DIR, "media")
sys.path.insert(0, ROOT_DIR)

from common import audio as audio_output
from common import spi_lcd
from common.button_input import GPIOButtons

import pygame


VIEW_W = 720
VIEW_H = 1280
START_Y = 1140
GOAL_Y = 150
STEP = 61
MOVE_COOLDOWN = 0.34          # 单击一步的节奏，防止连点瞬间通关
LIVES = 3
INVULN_SECONDS = 1.3
CRASH_HOLD = 1.3             # 撞车提示动画：先定格+提示，再退回起点

# (车道 y, 方向, 限速牌, 车辆基准速度)。方向 1=从左向右，-1=从右向左。
# 车道 y 与 assets/scene.png 烘焙位置严格一致：2 组双向双车道马路，
# 组内两车道紧挨（间距 LANE_H=128、方向相反），组间是大段草地安全岛。
LANE_H = 128                  # 与 scene.png 烘焙的单车道高度一致
LANES = [
	(256, -1, 130, 430.0),   # 组 A 上车道（向左）
	(384, 1, 60, 360.0),     # 组 A 下车道（向右，与上车道反向）
	(768, 1, 20, 300.0),     # 组 B 上车道（向右）
	(896, -1, 80, 380.0),    # 组 B 下车道（向左，与上车道反向）
]
# 同一车道内车辆固定相位间隔（逻辑 px），换算到屏幕约 187px，
# 远大于车宽，保证同屏相邻车辆永不重叠。
CAR_SPAN = VIEW_W + 400
CAR_TIERS = ("fast", "medium", "slow", "medium")

PAPER = (255, 249, 228)
INK = (26, 34, 30)
GOLD = (255, 201, 74)
SHADOW = (24, 30, 28)
BAR = (12, 18, 16, 235)
HUD_BG = (18, 30, 22, 238)

RACER_SOUNDS = ("button", "move", "crash", "win", "complete", "restart")
RACER_MUSIC = "gamemusic"


def create_audio():
	return audio_output.GameAudio(MEDIA_DIR, sounds=RACER_SOUNDS,
								  music=RACER_MUSIC, stream_music=True)


def present_frame(screen):
	if spi_lcd.is_simulate():
		window = pygame.display.get_surface()
		pygame.transform.scale(screen, window.get_size(), window)
		pygame.display.flip()
	else:
		spi_lcd.present()


class TrafficRacerGame:
	"""纯逻辑层：固定场景内逐格前进/后退，车辆横向快速穿梭。"""

	def __init__(self, rng=None, on_event=None):
		self.rng = rng or random.Random()
		self.on_event = on_event or (lambda name: None)
		self.reset()

	def reset(self):
		self.state = "title"
		self.score = 0
		self.level = 1
		self.lives = LIVES
		self.y = START_Y
		self.invuln = 0.0
		self.cooldown = 0.0
		self.hop = 0.0
		self.crash_timer = 0.0
		self.crash_y = START_Y
		self.pending_game_over = False
		self.hazards = []
		self.make_hazards()

	def emit(self, name):
		self.on_event(name)

	def start(self):
		self.score = 0
		self.level = 1
		self.lives = LIVES
		self.y = START_Y
		self.invuln = 0.0
		self.cooldown = 0.0
		self.hop = 0.0
		self.crash_timer = 0.0
		self.crash_y = START_Y
		self.pending_game_over = False
		self.make_hazards()
		self.state = "playing"
		self.emit("button")

	def make_hazards(self):
		"""每条车道 2 辆错开的车，同车道固定相位间隔 -> 永不重叠。

		车速按车道分档（快/中/慢/中），既有快慢差异又不会追尾叠在一起。
		"""
		hazards = []
		scale = 1.0 + (self.level - 1) * 0.12
		for index, (y, direction, limit, base_speed) in enumerate(LANES):
			tier = CAR_TIERS[index % len(CAR_TIERS)]
			factor = {"slow": 0.72, "medium": 1.0, "fast": 1.38}[tier]
			speed = base_speed * factor * scale
			for slot in range(2):
				# 相位在 [0, CAR_SPAN) 内均匀分布，两辆车永远相隔 CAR_SPAN/2
				phase = (index * 137 + slot * (CAR_SPAN // 2)) % CAR_SPAN
				x = phase - 240
				hazards.append({
					"kind": "car", "lane": index, "x": x, "y": y,
					"speed": speed, "tier": tier, "dir": direction,
					"variant": self.rng.randrange(30), "phase": phase,
				})
		self.hazards = hazards

	def handle(self, name):
		if name not in ("K1", "K2"):
			return False
		if self.state == "crashed":
			return True                 # 撞车提示动画期间锁定移动，避免误触
		if self.state in ("title", "game_over"):
			if name == "K1":
				self.start()
			return True
		if self.state == "win":
			if name == "K1":
				self.advance_level()
			return True
		if self.state != "playing" or self.cooldown > 0.0:
			return True
		new_y = self.y - STEP if name == "K1" else self.y + STEP
		new_y = max(GOAL_Y, min(START_Y, new_y))
		if new_y == self.y:
			return True
		self.y = new_y
		self.cooldown = MOVE_COOLDOWN
		self.hop = 0.16
		self.score = max(self.score, (START_Y - self.y) // STEP)
		self.emit("move")
		if self.y <= GOAL_Y:
			self.state = "win"
			self.score += 100 * self.level
			self.emit("win")
			self.emit("complete")
		return True

	def update(self, dt):
		dt = max(0.0, min(dt, 0.05))
		self.cooldown = max(0.0, self.cooldown - dt)
		self.hop = max(0.0, self.hop - dt)
		if self.state == "crashed":
			# 撞车提示：车流定格、玩家留在原地，倒计时结束后才复位/结算，
			# 让玩家看清"被撞了、少了一条命"，而不是瞬间被传送回起点。
			self.crash_timer = max(0.0, self.crash_timer - dt)
			if self.crash_timer <= 0.0:
				if self.pending_game_over:
					self.state = "game_over"
					self.emit("restart")
				else:
					self.y = START_Y
					self.invuln = INVULN_SECONDS
					self.cooldown = MOVE_COOLDOWN
					self.state = "playing"
			return
		if self.state != "playing":
			return
		self.invuln = max(0.0, self.invuln - dt)
		for h in self.hazards:
			# 用固定相位循环推进：同车道两车相位恒差 CAR_SPAN/2，
			# 无论方向/速度都永不重叠，也不会在回绕瞬间扎堆。
			h["phase"] = (h["phase"] + h["speed"] * dt) % CAR_SPAN
			h["x"] = (h["phase"] if h["dir"] > 0
					  else CAR_SPAN - h["phase"]) - 240
		if self.invuln > 0.0:
			return
		if self.collides():
			self.lives -= 1
			self.emit("crash")
			self.crash_y = self.y
			self.crash_timer = CRASH_HOLD
			self.pending_game_over = self.lives <= 0
			self.hop = 0.0
			self.cooldown = 0.0
			self.state = "crashed"

	def collides(self):
		"""玩家踩在车道带内且车经过中央泥路时判定碰撞。

		危险带 = 车道中心 ±(车道半高 - 18)，组内两条车道（间距 LANE_H=128）
		之间留出约 36px 的分隔线安全带，玩家需逐条穿过双车道马路。
		"""
		band = LANE_H // 2 - 18
		for h in self.hazards:
			if abs(h["y"] - self.y) > band:
				continue
			if abs(h["x"] - VIEW_W / 2) < 92:
				return True
		return False

	def advance_level(self):
		if self.state != "win":
			return
		self.level += 1
		self.y = START_Y
		self.invuln = INVULN_SECONDS
		self.cooldown = 0.0
		self.crash_timer = 0.0
		self.pending_game_over = False
		self.make_hazards()
		self.state = "playing"


class TrafficRacerDisplay:
	"""显示层：固定一屏原版场景 + 原版精灵与 HUD，保持比例居中。"""

	def __init__(self, screen):
		self.screen = screen
		self.width, self.height = screen.get_size()
		# 铺满整屏（横纵独立缩放），像原版一样占满竖屏，不留黑边
		self.scale_x = self.width / float(VIEW_W)
		self.scale_y = self.height / float(VIEW_H)
		self.scale = self.scale_x            # 精灵按横向比例
		self.render_w = self.width
		self.offset_x = 0
		self.title_font = self.load_font(max(16, int(self.height * 0.10)))
		self.hud_font = self.load_font(max(12, int(self.height * 0.055)))
		self.tip_font = self.load_font(max(11, int(self.height * 0.042)))
		self.crash_font = self.load_font(max(20, int(self.height * 0.075)))
		self.sprite_cache = {}
		self.tip_buttons = tip_button_rects(self.width, self.height)

		self.scene = self.load_image("scene.png").convert_alpha()
		self.background = self.scale_cover(
			self.load_image("background-sheet0.png"), (self.width, self.height))
		self.logo = self.load_image("gamelogo-sheet0.png")
		self.play_button = self.trim(self.load_image("btnplay-sheet0.png"))

		self.goal_car = self.trim(self.load_image("playercar-sheet0.png"))
		self.player_frames = []
		for row in range(3):
			for col in range(3):
				self.player_frames.append(self.crop_sheet(
					"player-sheet0.png", (1 + col * 70, 1 + row * 58, 68, 56)))
		self.car_frames = self.load_cars()


	def load_font(self, size):
		try:
			return spi_lcd.load_font(size)
		except RuntimeError:
			return pygame.font.Font(None, size)

	def load_image(self, name):
		return pygame.image.load(os.path.join(ASSET_DIR, name)).convert_alpha()

	def trim(self, image):
		rect = image.get_bounding_rect()
		return image.subsurface(rect).copy() if rect.width and rect.height else image

	def crop_sheet(self, name, rect, sheet=None):
		image = sheet if sheet is not None else self.load_image(name)
		return image.subsurface(rect).copy()

	def load_cars(self):
		"""原版车辆精灵表：5 列、单元格 201x94，车身 197x90 的横向小车。

		早期误用 204x114 的大格子，行步长比真实行高多 20px，每个格子会
		跨到下一行，把相邻两辆车各切一半拼起来，渲染出"竖车/两车叠在一起/
		车高溢出车道"的重叠观感。这里按实测格子精确裁切，只取前 48 帧
		（够 30 种车型随机用），减少启动开销。
		"""
		frames = []
		cell_w, cell_h, body_w, body_h = 201, 94, 197, 90
		for name in ("cars-sheet0.png", "cars-sheet1.png"):
			sheet = self.load_image(name)
			for row in range(11):
				for col in range(5):
					x = 2 + col * cell_w
					y = 2 + row * cell_h
					if x + body_w > sheet.get_width() or y + body_h > sheet.get_height():
						continue
					frames.append(self.trim(self.crop_sheet(
						name, (x, y, body_w, body_h), sheet=sheet)))
					if len(frames) >= 48:
						return frames
		return frames or [pygame.Surface((body_w, body_h), pygame.SRCALPHA)]

	def smooth(self, image, w, h=None):
		if h is None:
			h = max(1, int(round(w * image.get_height() / image.get_width())))
		return pygame.transform.smoothscale(image, (max(1, int(w)), max(1, int(h))))

	def sprite(self, image, key, logical_w):
		w = max(3, int(round(logical_w * self.scale)))
		cache_key = (key, w)
		result = self.sprite_cache.get(cache_key)
		if result is None:
			result = self.smooth(image, w)
			self.sprite_cache[cache_key] = result
		return result

	def lane_sprite(self, image, key, target_h):
		"""按车道高度定尺寸（而非屏幕宽度）。

		横屏时 scale_y 远小于 scale_x，若按宽度缩放，车会高过车道、
		上下溢出压到相邻草地/车道，形成"车道重叠"。这里把车高锁在
		车道高度的一个比例内，横竖屏都保证车身完整落在车道内。
		"""
		h = max(3, int(round(target_h)))
		w = max(3, int(round(h * image.get_width() / float(image.get_height()))))
		cache_key = (key, w, h)
		result = self.sprite_cache.get(cache_key)
		if result is None:
			result = pygame.transform.smoothscale(image, (w, h))
			self.sprite_cache[cache_key] = result
		return result

	def scale_cover(self, image, size):
		iw, ih = image.get_size()
		tw, th = size
		factor = max(tw / iw, th / ih)
		scaled = pygame.transform.smoothscale(
			image, (max(1, round(iw * factor)), max(1, round(ih * factor))))
		x = (scaled.get_width() - tw) // 2
		y = (scaled.get_height() - th) // 2
		return scaled.subsurface((x, y, tw, th)).copy()

	def px(self, value):
		return self.offset_x + int(round(value * self.scale_x))

	def sy(self, world_y):
		return int(round(world_y * self.scale_y))

	def text(self, value, font, color, center, outline=SHADOW, surface=None):
		target = surface if surface is not None else self.screen
		image = font.render(value, True, color)
		rect = image.get_rect(center=center)
		if outline:
			target.blit(font.render(value, True, outline), rect.move(1, 1))
		target.blit(image, rect)

	def draw_scene(self):
		scaled = pygame.transform.smoothscale(
			self.scene, (self.render_w, self.height))
		self.screen.blit(scaled, (self.offset_x, 0))

	def draw_hazards(self, game):
		lane_h = LANE_H * self.scale_y
		for h in game.hazards:
			y = self.sy(h["y"])
			if y < -80 or y > self.height + 80:
				continue
			variant = h["variant"] % len(self.car_frames)
			# 车高锁在车道高度的 70% 以内，绝不越过车道上下边线
			fill = {"slow": 0.70, "medium": 0.64, "fast": 0.58}[h["tier"]]
			img = self.lane_sprite(self.car_frames[variant],
								   "car%d" % variant, lane_h * fill)
			if h["dir"] < 0:
				img = pygame.transform.flip(img, True, False)
			self.screen.blit(img, (self.px(h["x"]) - img.get_width() // 2,
								   y - img.get_height() // 2))

	def draw_player(self, game, now):
		if game.invuln > 0.0 and int(now * 12) % 2:
			return
		frame = self.player_frames[int(now * 10) % len(self.player_frames)]
		img = self.sprite(frame, "player", 68)
		progress = 1.0 - game.hop / 0.16
		lift = math.sin(max(0.0, min(1.0, progress)) * math.pi) * 18 * self.scale
		self.screen.blit(img, (self.px(VIEW_W // 2) - img.get_width() // 2,
							   self.sy(game.y) - img.get_height() // 2 - lift))

	def draw_goal(self):
		# 按车道高度定尺寸，停在顶部草地中央，不压第 1 条车道/斑马线
		img = self.lane_sprite(self.goal_car, "goal", LANE_H * self.scale_y * 0.62)
		self.screen.blit(img, (self.px(VIEW_W // 2) - img.get_width() // 2,
							   self.sy(GOAL_Y) - img.get_height() // 2))

	def draw_hud(self, game):
		"""顶部一条细条：生命 / 关卡 / 分数。

		限速牌与方向箭头已烘焙进 scene.png，运行时不再重复绘制；
		底部上下三角按钮会压到起点车道与玩家，改用 draw_tips 细条提示，
		保持画面清爽、无重叠。
		"""
		bar_h = max(14, int(self.height * 0.058))
		bar = pygame.Surface((self.width, bar_h), pygame.SRCALPHA)
		bar.fill(HUD_BG)
		self.screen.blit(bar, (0, 0))
		cy = bar_h // 2
		pad = max(6, int(16 * self.scale))

		# 左侧：剩余生命（心形）
		heart = max(7, int(20 * self.scale))
		for index in range(LIVES):
			cx = pad + heart + index * (heart * 2 + max(3, int(6 * self.scale)))
			self.draw_heart(cx, cy, heart, index < game.lives)

		# 中间：关卡
		level = "LV %d" % game.level
		self.text(level, self.tip_font, GOLD, (self.width // 2, cy))
		# 右侧：分数
		score = "%d" % game.score
		self.text(score, self.tip_font, PAPER,
				  (self.width - pad - self.tip_font.size(score)[0] // 2, cy))

	def draw_heart(self, cx, cy, size, filled):
		half = size / 2.0
		points = [(cx, cy + half * 0.85), (cx - half, cy - half * 0.25),
				  (cx - half * 0.55, cy - half * 0.85), (cx, cy - half * 0.42),
				  (cx + half * 0.55, cy - half * 0.85), (cx + half, cy - half * 0.25)]
		pygame.draw.polygon(self.screen, (236, 96, 102) if filled else (90, 96, 94), points)

	def draw_banner(self, title, subtitle):
		box = pygame.Surface((self.width, max(1, int(self.height * 0.24))), pygame.SRCALPHA)
		box.fill((16, 42, 60, 255))   # 不透明，避免透出底层车辆/车道造成杂乱
		self.screen.blit(box, (0, self.height // 2 - box.get_height() // 2))
		cy = self.height // 2
		self.text(title, self.title_font, PAPER, (self.width // 2, cy - self.height * 0.04))
		self.text(subtitle, self.hud_font, GOLD, (self.width // 2, cy + self.height * 0.06))

	def draw_crash_flash(self, game):
		"""撞车瞬间全屏红闪，0.22s 内淡出，给出明确的受击反馈。"""
		elapsed = max(0.0, CRASH_HOLD - game.crash_timer)
		fade = 1.0 - min(1.0, elapsed / 0.22)
		if fade <= 0.0:
			return
		flash = pygame.Surface((self.width, self.height), pygame.SRCALPHA)
		flash.fill((255, 70, 45, int(110 * fade)))
		self.screen.blit(flash, (0, 0))

	def draw_crash(self, game, now):
		"""撞车提示横幅：旋转小人 + 剩余生命 + 倒计时进度条。

		全不透明底、元素全部收在横幅内部，不与场景车道/车辆互相压叠；
		小人旋转、进度条走动、全屏红闪构成"被撞了"的动画提示。
		"""
		elapsed = max(0.0, CRASH_HOLD - game.crash_timer)
		box_w = int(self.width * 0.90)
		box_h = max(int(self.height * 0.26), 76)
		box = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
		box.fill((88, 22, 22, 250))
		pygame.draw.rect(box, (255, 196, 92), (0, 0, box_w, box_h),
						 max(2, int(2 * self.scale)))

		# 左侧：被撞飞、不停旋转的玩家小人（原版精灵自带红色圆心，
		# 正好是个撞击点；不要再叠半透明红色，否则会填出一块方块底）
		icon = self.player_frames[int(now * 12) % len(self.player_frames)]
		iw = max(16, int(box_h * 0.48))
		img = pygame.transform.rotate(self.smooth(icon, iw),
									  (elapsed * 240) % 360)
		box.blit(img, (int(box_w * 0.17) - img.get_width() // 2,
					   (box_h - img.get_height()) // 2 - int(box_h * 0.04)))

		# 右侧：标题 + 副标题
		tx = int(box_w * 0.60)
		self.text("被撞了！", self.crash_font, (255, 226, 150),
				  (tx, int(box_h * 0.36)), surface=box)
		sub = ("剩余 %d 条命" % game.lives) if game.lives > 0 else "生命用尽"
		self.text(sub, self.tip_font, PAPER,
				  (tx, int(box_h * 0.62)), surface=box)

		# 底部倒计时进度条（告诉玩家还有多久回到起点）
		p = max(0.0, min(1.0, elapsed / CRASH_HOLD))
		bar_w = int(box_w * 0.82)
		bar_h = max(3, int(box_h * 0.07))
		bx = (box_w - bar_w) // 2
		by = box_h - bar_h - int(box_h * 0.09)
		pygame.draw.rect(box, (60, 42, 38), (bx, by, bar_w, bar_h))
		pygame.draw.rect(box, (255, 201, 74), (bx, by, int(bar_w * p), bar_h))

		# 全程不透明，避免淡入时透出底层树/斑马线/车辆显得杂乱
		self.screen.blit(box, ((self.width - box_w) // 2,
							   self.height // 2 - box_h // 2))

	def draw_tips(self, game):
		"""底部按键提示（半透明细条）。

		三段文字分别居中落在 tip_button_rects 的左/中/右命中区，
		让"看到的标签"与"点到的按键"严格一致（K1/K2/K3）。
		"""
		bar_h = max(12, int(self.height * 0.045))
		bar = pygame.Surface((self.width, bar_h), pygame.SRCALPHA)
		bar.fill(BAR)
		self.screen.blit(bar, (0, self.height - bar_h))
		cy = self.height - bar_h // 2
		if game.state == "crashed":
			left = "即将结束…" if game.pending_game_over else "准备重来…"
			labels = (left, "", "K3 返回")
		elif game.state == "playing":
			labels = ("K1 前进", "K2 后退", "K3 返回")
		else:
			labels = ("K1 继续", "", "K3 返回")
		for label, rect in zip(labels, self.tip_buttons):
			if label:
				self.text(label, self.tip_font, PAPER, (rect.centerx, cy))

	def draw_title(self):
		self.screen.blit(self.background, (0, 0))
		logo = self.sprite(self.logo, "logo", 600)
		self.screen.blit(logo, logo.get_rect(
			center=(self.width // 2, int(self.height * 0.30))))
		self.text("躲开车流 · 走到自己的车", self.tip_font, GOLD,
				  (self.width // 2, int(self.height * 0.52)))
		button = self.sprite(self.play_button, "play", 200)
		self.screen.blit(button, button.get_rect(
			center=(self.width // 2, int(self.height * 0.70))))

	def draw(self, game, now):
		if game.state == "title":
			self.draw_title()
			return
		self.draw_scene()
		self.draw_goal()
		self.draw_hazards(game)
		if game.state == "crashed":
			self.draw_crash_flash(game)
		if game.state in ("playing", "win"):
			self.draw_player(game, now)
		self.draw_hud(game)
		if game.state == "crashed":
			self.draw_crash(game, now)
		elif game.state == "win":
			self.draw_banner("过关！", "K1 进入下一关")
		elif game.state == "game_over":
			self.draw_banner("游戏结束", "K1 重新开始 · K3 返回")


def tip_button_rects(width, height):
	"""底部三等分按键命中区，覆盖屏幕下方 1/4（远大于可见提示条）。

	模拟窗口里其它游戏都用底部 27px 页脚三按钮操作，交通赛车也必须把
	"K1 前进 / K2 后退 / K3 返回" 做成真正可点的区域。早期版本把任何
	鼠标点击都当成 K1，导致"点 K2/K3 都是前进"；命中区若只贴着细提示条，
	点击稍偏上就会落空并退回 K1，所以这里放宽到屏幕下 1/4。
	上半屏点击仍保持 K1（点画面任意处前进/开始）的旧习惯。
	"""
	band = max(height // 4, 40)
	third = width // 3
	return (
		pygame.Rect(0, height - band, third, band),
		pygame.Rect(third, height - band, width - 2 * third, band),
		pygame.Rect(width - third, height - band, third, band),
	)


def key_action(event, button_rects=None):
	if event.type == pygame.KEYDOWN:
		if getattr(event, "repeat", False):
			return None
		if event.key in (pygame.K_1, pygame.K_KP1, pygame.K_UP, pygame.K_SPACE):
			return "K1"
		if event.key in (pygame.K_2, pygame.K_KP2, pygame.K_DOWN):
			return "K2"
		if event.key in (pygame.K_3, pygame.K_KP3, pygame.K_RETURN):
			return "K3"
		if event.key in (pygame.K_ESCAPE, pygame.K_q, pygame.K_BACKSPACE):
			return "RETURN"
	if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
		position = spi_lcd.mouse_position(event)
		if position is not None and button_rects is not None:
			for name, rect in zip(("K1", "K2", "K3"), button_rects):
				if rect.collidepoint(position):
					return name
		return "K1"
	return None


def _play_loop(screen, buttons, audio):
	display = TrafficRacerDisplay(screen)
	game = TrafficRacerGame(on_event=audio.play)
	audio.start_music()
	clock = pygame.time.Clock()
	running = True
	print("交通赛车已启动：K1 前进、K2 后退（单击一步），K3 返回。")

	while running:
		dt = clock.tick(30) / 1000.0
		if buttons is None:
			for event in pygame.event.get():
				if event.type == pygame.QUIT:
					running = False
					break
				# 模拟窗口：底部三个页脚按钮可点击（与项目其它游戏一致）
				action = key_action(event, display.tip_buttons)
				# 标题/结算页中段没有独立功能，点它等同"K1 继续/开始"
				if action == "K2" and game.state != "playing":
					action = "K1"
				if action == "K1":
					game.handle("K1")
				elif action == "K2":
					game.handle("K2")
				elif action in ("K3", "RETURN"):
					running = False
					break
		else:
			for action in buttons.poll():
				if action == "K1":
					game.handle("K1")
				elif action == "K2":
					game.handle("K2")
				elif action in ("K3", "QUIT"):
					running = False
					break
		if not running:
			break
		game.update(dt)
		display.draw(game, pygame.time.get_ticks() / 1000.0)
		display.draw_tips(game)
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
				buttons = GPIOButtons(gpio, hold_seconds=0)
			except Exception as error:
				raise RuntimeError("GPIO 初始化失败，请检查 RPi.GPIO 和按键连接。") from error
		else:
			pygame.display.set_caption("交通赛车")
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
