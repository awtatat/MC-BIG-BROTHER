import asyncio
import json
import os
import random
import re
import socket
import struct
import time
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
RCON_HOST = os.getenv("RCON_HOST")
RCON_PORT = int(os.getenv("RCON_PORT", 17583))
RCON_PASSWORD = os.getenv("RCON_PASSWORD")

if not TOKEN or not RCON_HOST or not RCON_PASSWORD:
    raise ValueError("Ошибка: не заполнены DISCORD_TOKEN, RCON_HOST или RCON_PASSWORD в .env!")

DATA_DIR = "/app/data" if os.path.exists("/app/data") else "."
LINKS_FILE = os.path.join(DATA_DIR, "links.json")
STATS_CACHE_FILE = os.path.join(DATA_DIR, "stats_cache.json")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")

DEFAULT_CONFIG = {
    "mc_to_discord": {},
    "discord_to_mc": {},
    "excluded_top": [],
    "sync_interval": 5,
}

pending_links = {}

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# ==================== АСИНХРОННЫЙ RCON-КЛИЕНТ (БЕЗ SIGNAL) ====================

class AsyncRCON:
    """Асинхронный RCON-клиент на asyncio.open_connection без использования signal.alarm."""

    def __init__(self, host: str, password: str, port: int = 25575, timeout: float = 10.0):
        self.host = host
        self.password = password
        self.port = port
        self.timeout = timeout
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._req_id = 0

    async def __aenter__(self):
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=self.timeout,
        )
        await self._authenticate()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.writer:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass

    def _next_id(self) -> int:
        self._req_id = (self._req_id % 100000) + 1
        return self._req_id

    async def _send_packet(self, pkt_type: int, payload: str) -> tuple[int, int, str]:
        assert self.writer is not None and self.reader is not None
        req_id = self._next_id()
        data = payload.encode("utf-8")
        length = 4 + 4 + len(data) + 2
        packet = struct.pack("<iii", length, req_id, pkt_type) + data + b"\x00\x00"
        self.writer.write(packet)
        await asyncio.wait_for(self.writer.drain(), timeout=self.timeout)
        return await self._read_packet()

    async def _read_packet(self) -> tuple[int, int, str]:
        assert self.reader is not None
        header = await asyncio.wait_for(self.reader.readexactly(4), timeout=self.timeout)
        (length,) = struct.unpack("<i", header)
        body = await asyncio.wait_for(self.reader.readexactly(length), timeout=self.timeout)
        req_id, pkt_type = struct.unpack("<ii", body[:8])
        payload = body[8:-2].decode("utf-8", errors="replace")
        return req_id, pkt_type, payload

    async def _authenticate(self):
        req_id, _, _ = await self._send_packet(3, self.password)
        if req_id == -1:
            raise ConnectionRefusedError("Неверный пароль RCON (RCON_PASSWORD)!")

    async def command(self, cmd: str) -> str:
        _, _, payload = await self._send_packet(2, cmd)
        return payload


# ==================== РАБОТА С JSON-ФАЙЛАМИ ====================

def load_json(filepath: str, default):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[JSON Ошибка] Не удалось прочитать {filepath}: {e}", flush=True)
    return json.loads(json.dumps(default))


def save_json(filepath: str, data):
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_config() -> dict:
    cfg = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
    return cfg


# ==================== RCON И СИНХРОНИЗАЦИЯ ====================

async def parse_papi_on_conn(rcon: AsyncRCON, nickname: str, placeholder: str) -> str | None:
    try:
        resp = await rcon.command(f"papi parse {nickname} {placeholder}")
        clean = re.sub(r"§[0-9a-fk-or]", "", resp).strip()
        if not clean or clean.startswith("%") or "not found" in clean.lower() or "unknown command" in clean.lower():
            return None
        return clean
    except Exception as e:
        print(f"[RCON PAPI Ошибка] {placeholder} для {nickname}: {e}", flush=True)
        return None


async def fetch_player_stats_on_conn(rcon: AsyncRCON, user_id: str, mc_nick: str, cache: dict) -> dict:
    user_stats = cache.get(
        user_id,
        {
            "nick": mc_nick,
            "kills": 0,
            "deaths": 0,
            "seconds": 0,
            "rank": "Игрок",
        },
    )
    user_stats["nick"] = mc_nick

    kills_raw = await parse_papi_on_conn(rcon, mc_nick, "%statistic_player_kills%")
    deaths_raw = await parse_papi_on_conn(rcon, mc_nick, "%statistic_deaths%")
    seconds_raw = await parse_papi_on_conn(rcon, mc_nick, "%statistic_seconds_played%")
    rank_raw = await parse_papi_on_conn(rcon, mc_nick, "%luckperms_primary_group_name%")

    if kills_raw is not None:
        digits = re.sub(r"\D", "", kills_raw)
        if digits:
            user_stats["kills"] = int(digits)

    if deaths_raw is not None:
        digits = re.sub(r"\D", "", deaths_raw)
        if digits:
            user_stats["deaths"] = int(digits)

    if seconds_raw is not None:
        digits = re.sub(r"\D", "", seconds_raw)
        if digits:
            user_stats["seconds"] = int(digits)

    if rank_raw:
        user_stats["rank"] = rank_raw

    cache[user_id] = user_stats
    return user_stats


async def sync_single_user_rcon(user_id: str, mc_nick: str, member_role_ids: set[int], cfg: dict) -> dict:
    cache = load_json(STATS_CACHE_FILE, {})
    mc_groups_state = {}

    try:
        async with AsyncRCON(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as rcon:
            user_stats = await fetch_player_stats_on_conn(rcon, user_id, mc_nick, cache)
            save_json(STATS_CACHE_FILE, cache)

            for role_id_str, lp_group in cfg.get("discord_to_mc", {}).items():
                role_id = int(role_id_str)
                if role_id in member_role_ids:
                    await rcon.command(f"lp user {mc_nick} parent add {lp_group}")
                else:
                    await rcon.command(f"lp user {mc_nick} parent remove {lp_group}")

            for lp_group in cfg.get("mc_to_discord", {}).keys():
                res = await parse_papi_on_conn(rcon, mc_nick, f"%luckperms_in_group_{lp_group}%")
                if res is not None:
                    mc_groups_state[lp_group] = res.lower() in ("yes", "true", "да")
    except Exception as e:
        print(f"[RCON Ошибка] Синхронизация {mc_nick}: {e}", flush=True)
        user_stats = cache.get(
            user_id,
            {"nick": mc_nick, "kills": 0, "deaths": 0, "seconds": 0, "rank": "Игрок"},
        )

    return {"stats": user_stats, "mc_groups": mc_groups_state}


async def rcon_batch_sync_all(members_map: dict[str, set[int]], cfg: dict) -> dict[str, dict[str, bool]]:
    links = load_json(LINKS_FILE, {})
    if not links:
        return {}

    cache = load_json(STATS_CACHE_FILE, {})
    excluded_ids = set(cfg.get("excluded_top", []))
    mc_to_discord = cfg.get("mc_to_discord", {})
    discord_to_mc = cfg.get("discord_to_mc", {})
    all_groups_states = {}

    try:
        async with AsyncRCON(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as rcon:
            for uid, mc_nick in links.items():
                try:
                    if uid not in excluded_ids:
                        await fetch_player_stats_on_conn(rcon, uid, mc_nick, cache)

                    if uid in members_map:
                        role_ids = members_map[uid]
                        for role_id_str, lp_group in discord_to_mc.items():
                            if int(role_id_str) in role_ids:
                                await rcon.command(f"lp user {mc_nick} parent add {lp_group}")
                            else:
                                await rcon.command(f"lp user {mc_nick} parent remove {lp_group}")

                        if mc_to_discord:
                            g_state = {}
                            for lp_group in mc_to_discord.keys():
                                res = await parse_papi_on_conn(rcon, mc_nick, f"%luckperms_in_group_{lp_group}%")
                                if res is not None:
                                    g_state[lp_group] = res.lower() in ("yes", "true", "да")
                            all_groups_states[uid] = g_state
                except Exception as inner_e:
                    print(f"[RCON Цикл] Ошибка на игроке {mc_nick}: {inner_e}", flush=True)
                    continue

        save_json(STATS_CACHE_FILE, cache)
    except Exception as e:
        print(f"[RCON Цикл] Не удалось подключиться к серверу: {e}", flush=True)

    return all_groups_states


async def rcon_send_code(nickname: str, code: str) -> tuple[bool, str]:
    tellraw_json = json.dumps(
        [
            {"text": "\n[Discord] ", "color": "blue", "bold": True},
            {"text": "Ваш код подтверждения: ", "color": "white"},
            {"text": code, "color": "green", "bold": True},
            {"text": "\nВведите ", "color": "gray"},
            {"text": f"/verify {code}", "color": "yellow"},
            {"text": " в Discord (действует 5 мин).\n", "color": "gray"},
        ],
        ensure_ascii=False,
    )
    try:
        async with AsyncRCON(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as rcon:
            resp = await rcon.command(f"tellraw {nickname} {tellraw_json}")
            low = resp.lower()
            if "no player was found" in low or "не найден" in low or "unknown" in low:
                return False, resp
            return True, resp
    except Exception as e:
        print(f"[RCON Ошибка] Отправка кода {nickname}: {e}", flush=True)
        return False, str(e)


async def rcon_cleanup_groups(mc_nick: str, groups: list[str]):
    if not groups:
        return
    try:
        async with AsyncRCON(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as rcon:
            for g in groups:
                await rcon.command(f"lp user {mc_nick} parent remove {g}")
    except Exception as e:
        print(f"[RCON Ошибка] Снятие групп с {mc_nick}: {e}", flush=True)


async def rcon_update_single_group(mc_nick: str, lp_group: str, add: bool):
    action = "add" if add else "remove"
    try:
        async with AsyncRCON(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as rcon:
            await rcon.command(f"lp user {mc_nick} parent {action} {lp_group}")
    except Exception as e:
        print(f"[RCON Ошибка] {action} {lp_group} для {mc_nick}: {e}", flush=True)


async def apply_discord_roles_from_mc(member: discord.Member, mc_groups_state: dict[str, bool], cfg: dict):
    mc_to_discord = cfg.get("mc_to_discord", {})
    for lp_group, has_group in mc_groups_state.items():
        role_id = mc_to_discord.get(lp_group)
        if not role_id:
            continue
        role = member.guild.get_role(int(role_id))
        if not role:
            continue
        try:
            if has_group and role not in member.roles:
                await member.add_roles(role, reason=f"Синхронизация группы LuckPerms: {lp_group}")
            elif not has_group and role in member.roles:
                await member.remove_roles(role, reason=f"Снятие группы LuckPerms: {lp_group}")
        except discord.Forbidden:
            print(f"[Discord Права] Нет прав управлять ролью {role.name} у {member.display_name}", flush=True)
        except Exception as e:
            print(f"[Discord Ошибка] Выдача роли {role.name}: {e}", flush=True)


def format_seconds(seconds: int) -> str:
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours}ч {minutes}м"
    return f"{minutes}м"


@tasks.loop(minutes=5)
async def background_sync_loop():
    cfg = get_config()
    links = load_json(LINKS_FILE, {})
    if not links:
        return

    members_by_id: dict[str, discord.Member] = {}
    members_roles_map: dict[str, set[int]] = {}

    for guild in bot.guilds:
        for uid in links.keys():
            member = guild.get_member(int(uid))
            if member:
                members_by_id[uid] = member
                members_roles_map[uid] = {r.id for r in member.roles}

    all_groups_states = await rcon_batch_sync_all(members_roles_map, cfg)

    for uid, g_state in all_groups_states.items():
        member = members_by_id.get(uid)
        if member:
            await apply_discord_roles_from_mc(member, g_state, cfg)


@bot.event
async def on_ready():
    cfg = get_config()
    interval = max(1, int(cfg.get("sync_interval", 5)))
    background_sync_loop.change_interval(minutes=interval)
    if not background_sync_loop.is_running():
        background_sync_loop.start()
    await bot.tree.sync()
    print(f"Бот {bot.user} запущен! Интервал синхронизации: {interval} мин.", flush=True)


@bot.tree.command(name="link", description="Шаг 1: Запросить код подтверждения в игру")
@app_commands.describe(nickname="Ваш точный ник на сервере Minecraft (вы должны быть в сети)")
async def slash_link(interaction: discord.Interaction, nickname: str):
    await interaction.response.defer(ephemeral=True)

    if not nickname.replace("_", "").isalnum() or not (3 <= len(nickname) <= 16):
        await interaction.followup.send(
            "❌ Некорректный ник. Используйте только латинские буквы, цифры и `_` (от 3 до 16 символов).",
            ephemeral=True,
        )
        return

    links = load_json(LINKS_FILE, {})
    user_id = str(interaction.user.id)

    for uid, saved_nick in links.items():
        if saved_nick.lower() == nickname.lower() and uid != user_id:
            await interaction.followup.send(
                "❌ Этот ник уже привязан к другому аккаунту Discord!",
                ephemeral=True,
            )
            return

    code = str(random.randint(100000, 999999))
    is_sent, server_resp = await rcon_send_code(nickname, code)

    if not is_sent:
        resp_info = f"\n*(Ответ сервера: `{server_resp}`)*" if server_resp else ""
        await interaction.followup.send(
            f"❌ Игрок **`{nickname}`** сейчас не в сети или RCON недоступен!\n"
            f"Зайдите на сервер Minecraft и повторите `/link {nickname}`.{resp_info}",
            ephemeral=True,
        )
        return

    pending_links[user_id] = {
        "nick": nickname,
        "code": code,
        "expires": time.time() + 300,
    }

    await interaction.followup.send(
        f"📩 Код подтверждения отправлен вам в личный чат на сервере (**`{nickname}`**).\n"
        f"Чтобы завершить привязку, введите скрытую команду `/verify` и полученный код.",
        ephemeral=True,
    )


@bot.tree.command(name="verify", description="Шаг 2: Ввести 6-значный код из чата Minecraft")
@app_commands.describe(code="6-значный код, который пришел вам в игре")
async def slash_verify(interaction: discord.Interaction, code: str):
    await interaction.response.defer(ephemeral=True)
    user_id = str(interaction.user.id)
    pending = pending_links.get(user_id)

    if not pending:
        await interaction.followup.send(
            "❌ Вы не запрашивали код. Сначала используйте команду `/link Ваш_Ник`.",
            ephemeral=True,
        )
        return

    if time.time() > pending["expires"]:
        del pending_links[user_id]
        await interaction.followup.send(
            "⌛ Время действия кода истекло (5 минут). Запросите новый через `/link`.",
            ephemeral=True,
        )
        return

    if code.strip() != pending["code"]:
        await interaction.followup.send(
            "❌ Неверный код! Проверьте сообщение в чате Minecraft.",
            ephemeral=True,
        )
        return

    nickname = pending["nick"]
    del pending_links[user_id]

    links = load_json(LINKS_FILE, {})
    links[user_id] = nickname
    save_json(LINKS_FILE, links)

    cfg = get_config()
    role_ids = {r.id for r in interaction.user.roles} if isinstance(interaction.user, discord.Member) else set()
    sync_res = await sync_single_user_rcon(user_id, nickname, role_ids, cfg)

    if isinstance(interaction.user, discord.Member):
        await apply_discord_roles_from_mc(interaction.user, sync_res["mc_groups"], cfg)

    await interaction.followup.send(
        f"✅ Аккаунт **`{nickname}`** успешно подтвержден и привязан! Ваши роли и статистика синхронизированы.",
        ephemeral=True,
    )


@bot.tree.command(name="unlink", description="Отвязать аккаунт Minecraft от вашего Discord")
async def slash_unlink(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    links = load_json(LINKS_FILE, {})
    user_id = str(interaction.user.id)
    mc_nick = links.pop(user_id, None)

    if not mc_nick:
        await interaction.followup.send(
            "❌ К вашему Discord не привязан ни один аккаунт Minecraft.",
            ephemeral=True,
        )
        return

    save_json(LINKS_FILE, links)

    cache = load_json(STATS_CACHE_FILE, {})
    if user_id in cache:
        del cache[user_id]
        save_json(STATS_CACHE_FILE, cache)

    cfg = get_config()
    groups_to_remove = list(cfg.get("discord_to_mc", {}).values())
    await rcon_cleanup_groups(mc_nick, groups_to_remove)

    if isinstance(interaction.user, discord.Member):
        for role_id in cfg.get("mc_to_discord", {}).values():
            role = interaction.user.guild.get_role(int(role_id))
            if role and role in interaction.user.roles:
                try:
                    await interaction.user.remove_roles(role, reason="Отвязка аккаунта Minecraft")
                except Exception:
                    pass

    await interaction.followup.send(
        f"🔓 Ник **`{mc_nick}`** отвязан от вашего аккаунта.",
        ephemeral=True,
    )


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles == after.roles:
        return

    links = load_json(LINKS_FILE, {})
    mc_nick = links.get(str(after.id))
    if not mc_nick:
        return

    cfg = get_config()
    discord_to_mc = cfg.get("discord_to_mc", {})
    if not discord_to_mc:
        return

    before_ids = {r.id for r in before.roles}
    after_ids = {r.id for r in after.roles}

    for role_id_str, lp_group in discord_to_mc.items():
        role_id = int(role_id_str)
        if role_id not in before_ids and role_id in after_ids:
            await rcon_update_single_group(mc_nick, lp_group, True)
        elif role_id in before_ids and role_id not in after_ids:
            await rcon_update_single_group(mc_nick, lp_group, False)


@bot.command(name="я", aliases=["Я", "z", "Z", "me"])
async def my_profile(ctx: commands.Context):
    target = ctx.author
    user_id = str(target.id)
    links = load_json(LINKS_FILE, {})
    mc_nick = links.get(user_id)

    if not mc_nick:
        await ctx.reply(
            "❌ Ваш аккаунт еще не привязан! Используйте `/link Ваш_Ник`, чтобы привязать профиль (подробнее: `!хелп привязка`).",
            mention_author=False,
        )
        return

    async with ctx.typing():
        cfg = get_config()
        role_ids = {r.id for r in target.roles} if isinstance(target, discord.Member) else set()
        sync_res = await sync_single_user_rcon(user_id, mc_nick, role_ids, cfg)

        if isinstance(target, discord.Member):
            await apply_discord_roles_from_mc(target, sync_res["mc_groups"], cfg)

        stats = sync_res["stats"]
        kills = stats.get("kills", 0)
        deaths = stats.get("deaths", 0)
        kd = round(kills / deaths, 2) if deaths > 0 else float(kills)
        playtime_str = format_seconds(stats.get("seconds", 0))
        mc_rank = stats.get("rank", "Игрок")

        discord_roles = [
            role.mention for role in reversed(target.roles) if not role.is_default()
        ] if isinstance(target, discord.Member) else []
        roles_text = ", ".join(discord_roles) if discord_roles else "Нет ролей"

        embed = discord.Embed(
            title=f"👤 Ваша статистика: {mc_nick}",
            color=target.color if target.color.value != 0 else discord.Color.blurple(),
        )
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{mc_nick}/128")

        embed.add_field(name="🎖️ Ранг на сервере", value=f"`{mc_rank.upper()}`", inline=True)
        embed.add_field(name="⏳ Наиграно времени", value=f"**{playtime_str}**", inline=True)
        embed.add_field(
            name="⚔️ Боевая статистика",
            value=f"Убийств: **{kills}** • Смертей: **{deaths}** • K/D: **{kd}**",
            inline=False,
        )
        embed.add_field(name="🎭 Ваши роли", value=roles_text, inline=False)
        embed.set_footer(text="Данные обновлены напрямую с сервера")

    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="топ", aliases=["Топ", "ТОП", "top", "TOP"])
async def leaderboard(ctx: commands.Context, category: str = "убийства"):
    cat = category.lower().strip()
    cat_map = {
        "убийства": "kills",
        "киллы": "kills",
        "kills": "kills",
        "смерти": "deaths",
        "deaths": "deaths",
        "кд": "kd",
        "kd": "kd",
        "время": "time",
        "онлайн": "time",
        "time": "time",
    }

    if cat not in cat_map:
        await ctx.reply(
            "❌ Неизвестная категория. Доступно: `!топ убийства`, `!топ смерти`, `!топ кд`, `!топ время`.",
            mention_author=False,
        )
        return

    chosen = cat_map[cat]
    cfg = get_config()
    links = load_json(LINKS_FILE, {})
    excluded_ids = set(cfg.get("excluded_top", []))

    members_roles_map = {}
    for guild in bot.guilds:
        for uid in links.keys():
            m = guild.get_member(int(uid))
            if m:
                members_roles_map[uid] = {r.id for r in m.roles}

    await rcon_batch_sync_all(members_roles_map, cfg)
    cache = load_json(STATS_CACHE_FILE, {})

    players_data = []
    for uid, mc_nick in links.items():
        if uid in excluded_ids:
            continue
        stats = cache.get(uid, {"kills": 0, "deaths": 0, "seconds": 0})
        kills = stats.get("kills", 0)
        deaths = stats.get("deaths", 0)
        kd = round(kills / deaths, 2) if deaths > 0 else float(kills)
        players_data.append(
            {
                "nick": mc_nick,
                "kills": kills,
                "deaths": deaths,
                "kd": kd,
                "seconds": stats.get("seconds", 0),
            }
        )

    if not players_data:
        await ctx.reply("📉 Пока нет данных для отображения таблицы лидеров.", mention_author=False)
        return

    titles = {
        "kills": ("⚔️ Топ игроков по убийствам", lambda x: x["kills"], lambda x: f"**{x['kills']}** убийств"),
        "deaths": ("💀 Топ игроков по смертям", lambda x: x["deaths"], lambda x: f"**{x['deaths']}** смертей"),
        "kd": ("🎯 Топ игроков по K/D", lambda x: x["kd"], lambda x: f"**{x['kd']}** K/D ({x['kills']}/{x['deaths']})"),
        "time": ("⏳ Топ игроков по наигранному времени", lambda x: x["seconds"], lambda x: f"**{format_seconds(x['seconds'])}**"),
    }

    title, sort_key, value_formatter = titles[chosen]
    players_data.sort(key=sort_key, reverse=True)
    top_10 = players_data[:10]

    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, p in enumerate(top_10):
        prefix = medals[idx] if idx < 3 else f"**{idx + 1}.**"
        lines.append(f"{prefix} `{p['nick']}` — {value_formatter(p)}")

    embed = discord.Embed(
        title=title,
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Другие категории: !топ убийства | !топ смерти | !топ кд | !топ время")
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="хелп", aliases=["Хелп", "help", "Help", "помощь"])
async def help_command(ctx: commands.Context, topic: str = None):
    if not topic:
        embed = discord.Embed(
            title="📖 Справка по командам бота",
            description="Выберите раздел или напишите `!хелп <команда>` для подробностей:",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="🔗 Привязка аккаунта (скрытые команды)",
            value=(
                "• `/link <ник>` — запросить код подтверждения в игру\n"
                "• `/verify <код>` — подтвердить привязку кодом из чата игры\n"
                "• `/unlink` — отвязать аккаунт Minecraft\n"
                "👉 Подробная инструкция: **`!хелп привязка`**"
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Статистика и рейтинги",
            value=(
                "• `!я` — ваша личная статистика, ранг и роли\n"
                "• `!топ [категория]` — таблица лидеров (`убийства`, `смерти`, `кд`, `время`)"
            ),
            inline=False,
        )
        if isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
            embed.add_field(
                name="⚙️ Для администраторов",
                value="• `!настройки` — управление синхронизацией ролей и топом (`!хелп настройки`)",
                inline=False,
            )
        await ctx.reply(embed=embed, mention_author=False)
        return

    t = topic.lower().strip()
    if t in ("привязка", "link", "verify", "аккаунт"):
        embed = discord.Embed(
            title="🔗 Пошаговая привязка аккаунта Minecraft",
            description=(
                "**Зачем это нужно?**\n"
                "Привязка связывает ваш профиль **Discord** и игровой ник **Minecraft**. Это позволяет:\n"
                "• Автоматически получать роли в Discord за донат-привилегии в игре;\n"
                "• Получать бонусы в игре за роли в Discord (например, за буст сервера);\n"
                "• Смотреть свою статистику (`!я`) и участвовать в таблице лидеров (`!топ`).\n\n"
                "**Как привязать аккаунт (3 шага):**\n"
                "**1.** Зайдите на наш сервер Minecraft (вы должны быть в сети).\n"
                "**2.** Введите в любом канале Discord скрытую команду `/link Ваш_Ник` (сообщение видите только вы).\n"
                "**3.** В личный чат в игре придет 6-значный код. Введите в Discord `/verify Код` (код действует 5 минут)."
            ),
            color=discord.Color.green(),
        )
        await ctx.reply(embed=embed, mention_author=False)
    elif t in ("я", "стата", "статистика", "me"):
        embed = discord.Embed(
            title="👤 Команда !я",
            description=(
                "Показывает **только вашу** актуальную статистику с сервера:\n"
                "• Текущий донат-ранг на сервере;\n"
                "• Наигранное время;\n"
                "• Количество убийств, смертей и соотношение K/D;\n"
                "• Ваши текущие роли в Discord.\n\n"
                "*Просмотр чужой статистики отключен в целях конфиденциальности.*"
            ),
            color=discord.Color.blurple(),
        )
        await ctx.reply(embed=embed, mention_author=False)
    elif t in ("топ", "top", "лидеры"):
        embed = discord.Embed(
            title="🏆 Команда !топ",
            description=(
                "Выводит топ-10 привязанных игроков сервера по выбранному показателю:\n"
                "• `!топ убийства` — по количеству убийств игроков\n"
                "• `!топ смерти` — по количеству смертей\n"
                "• `!топ кд` — по лучшему соотношению убийств к смертям\n"
                "• `!топ время` — по общему наигранному времени"
            ),
            color=discord.Color.gold(),
        )
        await ctx.reply(embed=embed, mention_author=False)
    elif t in ("настройки", "config", "админ"):
        embed = discord.Embed(
            title="⚙️ Панель настроек (!настройки)",
            description=(
                "Доступна только администраторам сервера:\n"
                "• `!настройки` — показать текущие связки ролей и исключения\n"
                "• `!настройки из_игры <группа_LP> @Роль` — привязать донат из игры к роли Discord\n"
                "• `!настройки из_дс @Роль <группа_LP>` — привязать роль Discord к группе в игре\n"
                "• `!настройки топ_исключить @Игрок` — скрыть или вернуть игрока в `!топ`\n"
                "• `!настройки интервал <минуты>` — изменить частоту фоновой проверки (от 1 до 60)"
            ),
            color=discord.Color.orange(),
        )
        await ctx.reply(embed=embed, mention_author=False)
    else:
        await ctx.reply("❌ Раздел справки не найден. Напишите `!хелп` для просмотра всех команд.", mention_author=False)


@bot.command(name="настройки", aliases=["Настройки", "config", "settings"])
@commands.has_permissions(administrator=True)
async def admin_settings(ctx: commands.Context, action: str = None, arg1: str = None, arg2: str = None):
    cfg = get_config()

    if not action:
        mc_to_ds_lines = []
        for lp_grp, r_id in cfg.get("mc_to_discord", {}).items():
            role = ctx.guild.get_role(int(r_id)) if ctx.guild else None
            r_name = role.mention if role else f"`ID:{r_id}`"
            mc_to_ds_lines.append(f"• Группа **`{lp_grp}`** ➔ {r_name}")

        ds_to_mc_lines = []
        for r_id, lp_grp in cfg.get("discord_to_mc", {}).items():
            role = ctx.guild.get_role(int(r_id)) if ctx.guild else None
            r_name = role.mention if role else f"`ID:{r_id}`"
            ds_to_mc_lines.append(f"• {r_name} ➔ Группа **`{lp_grp}`**")

        excl_lines = []
        for uid in cfg.get("excluded_top", []):
            m = ctx.guild.get_member(int(uid)) if ctx.guild else None
            excl_lines.append(m.mention if m else f"`ID:{uid}`")

        embed = discord.Embed(
            title="⚙️ Текущие настройки бота",
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="🎮 Игра ➔ Discord (главный: Minecraft)",
            value="\n".join(mc_to_ds_lines) if mc_to_ds_lines else "Не настроено (`!настройки из_игры <группа> @Роль`)",
            inline=False,
        )
        embed.add_field(
            name="💬 Discord ➔ Игра (главный: Discord)",
            value="\n".join(ds_to_mc_lines) if ds_to_mc_lines else "Не настроено (`!настройки из_дс @Роль <группа>`)",
            inline=False,
        )
        embed.add_field(
            name="🚫 Исключены из !топ",
            value=", ".join(excl_lines) if excl_lines else "Никто не исключен",
            inline=False,
        )
        embed.add_field(
            name="⏱️ Интервал фоновой синхронизации",
            value=f"Каждые **{cfg.get('sync_interval', 5)} мин.**",
            inline=False,
        )
        embed.set_footer(text="Подробные команды управления: !хелп настройки")
        await ctx.reply(embed=embed, mention_author=False)
        return

    act = action.lower().strip()

    if act == "из_игры":
        if not arg1 or not ctx.message.role_mentions:
            await ctx.reply("❌ Формат: `!настройки из_игры <группа_LP> @Роль`", mention_author=False)
            return
        lp_group = arg1.lower().strip()
        role = ctx.message.role_mentions[0]
        role_id_str = str(role.id)

        if role_id_str in cfg.get("discord_to_mc", {}):
            await ctx.reply(
                f"❌ Роль {role.mention} уже используется в направлении **Discord ➔ Игра**! Сначала удалите её оттуда.",
                mention_author=False,
            )
            return

        mc_to_ds = cfg.setdefault("mc_to_discord", {})
        if lp_group in mc_to_ds and str(mc_to_ds[lp_group]) == role_id_str:
            del mc_to_ds[lp_group]
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"🗑️ Связка **`{lp_group}`** ➔ {role.mention} удалена.", mention_author=False)
        else:
            mc_to_ds[lp_group] = role_id_str
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"✅ Сохранено: группа **`{lp_group}`** в игре будет выдавать роль {role.mention}.", mention_author=False)

    elif act == "из_дс":
        if not ctx.message.role_mentions or not arg2:
            await ctx.reply("❌ Формат: `!настройки из_дс @Роль <группа_LP>`", mention_author=False)
            return
        role = ctx.message.role_mentions[0]
        role_id_str = str(role.id)
        lp_group = arg2.lower().strip()

        if role_id_str in [str(v) for v in cfg.get("mc_to_discord", {}).values()]:
            await ctx.reply(
                f"❌ Роль {role.mention} уже используется в направлении **Игра ➔ Discord**! Сначала удалите её оттуда.",
                mention_author=False,
            )
            return

        ds_to_mc = cfg.setdefault("discord_to_mc", {})
        if role_id_str in ds_to_mc and ds_to_mc[role_id_str] == lp_group:
            del ds_to_mc[role_id_str]
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"🗑️ Связка {role.mention} ➔ **`{lp_group}`** удалена.", mention_author=False)
        else:
            ds_to_mc[role_id_str] = lp_group
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"✅ Сохранено: роль {role.mention} будет выдавать группу **`{lp_group}`** в игре.", mention_author=False)

    elif act == "топ_исключить":
        if not ctx.message.mentions:
            await ctx.reply("❌ Формат: `!настройки топ_исключить @Пользователь`", mention_author=False)
            return
        target = ctx.message.mentions[0]
        uid = str(target.id)
        excluded = cfg.setdefault("excluded_top", [])
        if uid in excluded:
            excluded.remove(uid)
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"✅ Пользователь {target.mention} **возвращен** в таблицу лидеров `!топ`.", mention_author=False)
        else:
            excluded.append(uid)
            save_json(CONFIG_FILE, cfg)
            await ctx.reply(f"🚫 Пользователь {target.mention} **исключен** из таблицы лидеров `!топ`.", mention_author=False)

    elif act == "интервал":
        if not arg1 or not arg1.isdigit() or not (1 <= int(arg1) <= 60):
            await ctx.reply("❌ Укажите число минут от 1 до 60: `!настройки интервал 5`", mention_author=False)
            return
        minutes = int(arg1)
        cfg["sync_interval"] = minutes
        save_json(CONFIG_FILE, cfg)
        background_sync_loop.change_interval(minutes=minutes)
        await ctx.reply(f"✅ Интервал фоновой синхронизации изменен на **{minutes} мин.**", mention_author=False)

    else:
        await ctx.reply("❌ Неизвестный параметр. Напишите `!хелп настройки` для списка команд.", mention_author=False)


@admin_settings.error
async def admin_settings_error(ctx: commands.Context, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.reply("❌ Эта команда доступна только администраторам сервера.", mention_author=False)


if __name__ == "__main__":
    bot.run(TOKEN)
