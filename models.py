"""SQLite storage for players, sessions and gift claims."""

import json
import random
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import mpivr20_cms as cms
from climbgame import ClimbBattle
from countgame import CountBattle
from minigame import StoneBattle
from momgame import MomBattle
from spellgame import SpellBattle
from migrations import (
    m001_add_gift_label,
    m002_add_permission,
    m003_add_settings,
    m004_add_draw_order,
    m005_add_gift_description,
    m006_add_exchange,
    m007_add_minigame,
    m008_add_game_kind,
    m009_add_exchange_transfers,
    m010_add_password_changed,
    m010_add_gift_hearts,
    m011_add_feast_replies,
)

PERMISSIONS = ("user", "admin")
EXCHANGE_ROUND_SEC = 120
MINIGAME_SEC = 60
FEAST_STAGE = "feast"
FEAST_REPLY_MIN = 4
FEAST_REPLY_MAX = 50
EXCHANGE_STAGE = "exchange"  # 進入這個階段時重新洗抽獎順序
GIFT_HEART_LIMIT = 5
DESCRIPTION_MAX = 50  # 禮物描述字數上限
DESCRIBE_STAGES = ("reveal", "exchange")  # 可以寫／改禮物描述的階段
DESCRIPTION_PUBLIC_STAGES = ("exchange", "feast")  # 描述對所有人公開的階段（聚光燈講話框）
PRACTICE_STAGE = "reveal"  # 試玩大廳開放的階段
PRIVATE_PASSWORD_STAGE = "reveal"  # 從這個階段起：一般人登入要先改一次暗號、管理頁看不到別人的暗號

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    en_name     TEXT NOT NULL UNIQUE,
    animal      TEXT NOT NULL,
    password    TEXT NOT NULL,
    gift_order  INTEGER NOT NULL,
    claimed_by  INTEGER REFERENCES players(id),
    claimed_at  DATETIME,
    created_at  DATETIME NOT NULL,
    is_deleted  INTEGER DEFAULT 0,
    deleted_at  DATETIME
);
CREATE INDEX IF NOT EXISTS idx_players_en_name ON players(en_name);
CREATE INDEX IF NOT EXISTS idx_players_claimed_by ON players(claimed_by);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    player_id   INTEGER NOT NULL REFERENCES players(id),
    created_at  DATETIME NOT NULL,
    is_deleted  INTEGER DEFAULT 0,
    deleted_at  DATETIME
);
CREATE INDEX IF NOT EXISTS idx_sessions_player_id ON sessions(player_id);
"""


def utc_now() -> str:
    """Return the current UTC time as 'YYYY-MM-DD HH:MM:SS'."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def epoch_to_utc(epoch: float) -> str:
    """Convert epoch seconds to a UTC 'YYYY-MM-DD HH:MM:SS' string."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def draw_seed_now() -> str:
    """Return the current local time as 'yyyymmddhhmm', the seed for shuffling the draw order."""
    return datetime.now().strftime("%Y%m%d%H%M")


def feast_reply_length(text: str) -> int:
    """Count non-whitespace characters for the minimum length."""
    return sum(not char.isspace() for char in text)


class GameDB:
    """Players, login sessions and gift claims.

    Each player row is also that player's gift. A gift is claimed when
    ``claimed_by`` is set; the claimer is not always the row's owner because
    two players can share an animal (both squirrels may take either gift).
    """

    def __init__(self, db_path: Path) -> None:
        """Open the database and create tables if needed."""
        self.db_path = Path(db_path).absolute()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            m001_add_gift_label.apply(self.conn)
            m002_add_permission.apply(self.conn)
            m003_add_settings.apply(self.conn)
            m004_add_draw_order.apply(self.conn)
            m005_add_gift_description.apply(self.conn)
            m006_add_exchange.apply(self.conn)
            m007_add_minigame.apply(self.conn)
            m008_add_game_kind.apply(self.conn)
            m009_add_exchange_transfers.apply(self.conn)
            m010_add_password_changed.apply(self.conn)
            m010_add_gift_hearts.apply(self.conn)
            m011_add_feast_replies.apply(self.conn)
        # 交換禮物遊戲參數；沙盒可改 round_sec 縮短測試
        self.round_sec: float = EXCHANGE_ROUND_SEC
        self.max_challengers: int = cms.MAX_CHALLENGERS
        self.start_tickets: int = cms.START_TICKETS
        # 小遊戲參數；沙盒可改 game_sec 縮短
        self.game_prep_sec: float = cms.GAME_PREP_SEC
        self.game_sec: float = MINIGAME_SEC
        self.game_reveal_sec: float = cms.GAME_REVEAL_SEC
        self.game_hp: int = cms.GAME_HP
        self.count_game_sec: float = MINIGAME_SEC
        self.count_bots: int = cms.COUNT_BOTS
        self.climb_game_sec: float = MINIGAME_SEC
        self.spell_game_sec: float = MINIGAME_SEC
        self.mom_game_sec: float = MINIGAME_SEC
        self.game_mode: str = "random"  # 小遊戲種類：random（隨機）／stones／count／climb／spell／mom；沙盒可指定
        self.spin_sec: float = cms.SPIN_SEC
        self.battle: StoneBattle | CountBattle | ClimbBattle | SpellBattle | MomBattle | None = None  # 進行中的小遊戲（只在記憶體）
        self.battle_kind: str | None = None  # stones / count / climb / spell / mom
        self.battle_spin_end: float = 0.0  # 轉盤轉完的時間；之前不公開遊戲種類
        self.battle_round_id: int | None = None
        self._token_ids: dict[str, int] = {}  # 小遊戲每秒很多次請求，token→player id 快取免得一直查 DB
        # 試玩大廳：每人一局「自己＋電腦」的小遊戲，只在記憶體、不寫 DB，跟正式交換禮物完全分開
        self.practice: dict[int, dict[str, Any]] = {}  # player id -> {"kind", "battle"}
        print(f"[models] DB ready: {db_path}")

    def player_count(self) -> int:
        """Return how many active players exist."""
        return self.conn.execute("SELECT COUNT(*) FROM players WHERE is_deleted = 0").fetchone()[0]

    def has_draw_order(self) -> bool:
        """Return True when any active gift already has a draw position."""
        row = self.conn.execute(
            "SELECT 1 FROM players WHERE draw_order IS NOT NULL AND is_deleted = 0 LIMIT 1"
        ).fetchone()
        return row is not None

    def shuffle_draw_order(self, seed: str | None = None, by: int | None = None) -> str:
        """Shuffle the draw order from ``seed`` (default: now as yyyymmddhhmm); returns the seed used."""
        with self.lock:
            return self._shuffle_draw_order(seed, by)

    def _shuffle_draw_order(self, seed: str | None, by: int | None) -> str:
        """Shuffle every active gift's draw position (0-based) and record the seed; caller holds the lock.

        The same seed always gives the same order (gifts are shuffled from id
        order), so the order can be reproduced from settings.draw_seed. Neither
        the order nor the seed is printed. Deleted gifts get NULL.
        """
        seed = seed or draw_seed_now()
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM players WHERE is_deleted = 0 ORDER BY id")]
        random.Random(seed).shuffle(ids)
        self.conn.execute("UPDATE players SET draw_order = NULL")
        self.conn.executemany(
            "UPDATE players SET draw_order = ? WHERE id = ?", [(i, gift_id) for i, gift_id in enumerate(ids)]
        )
        self.conn.execute(
            "INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('draw_seed', ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at, "
            "updated_by = excluded.updated_by",
            (seed, utc_now(), by),
        )
        self.conn.commit()
        print(f"[models] draw order shuffled: {len(ids)} gifts")
        return seed

    def draw_order(self) -> list[int]:
        """Return active gift ids in draw order; gifts without a position (added later) go last."""
        rows = self.conn.execute(
            "SELECT id FROM players WHERE is_deleted = 0 "
            "ORDER BY draw_order IS NULL, draw_order, gift_order"
        ).fetchall()
        return [r["id"] for r in rows]

    def add_player(self, en_name: str, animal: str, password: str, permission: str = "user") -> int:
        """Add a player (and their gift) after the existing gifts; returns the new id.

        Appending keeps the wall order and every claim already made untouched.
        Raises ValueError when the name already exists or the permission is unknown.
        """
        en_name, animal = en_name.strip(), animal.strip()
        if not en_name or not animal:
            raise ValueError("名字和動物都要填")
        if permission not in PERMISSIONS:
            raise ValueError(f"permission 只能是 {' / '.join(PERMISSIONS)}")
        with self.lock:
            old = self.conn.execute("SELECT id, is_deleted FROM players WHERE en_name = ?", (en_name,)).fetchone()
            if old is not None and not old["is_deleted"]:
                raise ValueError(f"{en_name} 已經存在")
            last = self.conn.execute("SELECT MAX(gift_order) FROM players").fetchone()[0]
            order = 0 if last is None else last + 1
            if old is not None:
                # 之前刪掉的同名使用者：復原成全新的一份禮物
                self.conn.execute(
                    "UPDATE players SET animal = ?, password = ?, permission = ?, gift_order = ?, claimed_by = NULL, "
                    "claimed_at = NULL, label = NULL, labeled_at = NULL, description = NULL, described_at = NULL, "
                    "password_changed = 0, is_deleted = 0, deleted_at = NULL WHERE id = ?",
                    (animal, password, permission, order, old["id"]),
                )
                new_id = old["id"]
            else:
                cur = self.conn.execute(
                    "INSERT INTO players (en_name, animal, password, gift_order, permission, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (en_name, animal, password, order, permission, utc_now()),
                )
                new_id = cur.lastrowid
            self.conn.commit()
        print(f"[models] player added: {en_name} ({animal}, {permission})")
        return new_id

    def update_player(
        self,
        player_id: int,
        en_name: str,
        animal: str,
        permission: str,
        password: str | None,
        role_passwords: dict[str, str],
        keep_password: bool = False,
    ) -> None:
        """Edit a player's name, animal, permission and password; claims and labels are kept.

        When the permission changes and no new password was typed, the password
        switches to that role's default (``role_passwords``). A typed password
        always wins. With ``keep_password`` (the password is hidden from the
        admin) the password is never touched. Raises ValueError on empty fields,
        an unknown permission or a duplicate name.
        """
        en_name, animal = en_name.strip(), animal.strip()
        if not en_name or not animal:
            raise ValueError("名字和動物都要填")
        if permission not in PERMISSIONS:
            raise ValueError(f"permission 只能是 {' / '.join(PERMISSIONS)}")
        with self.lock:
            row = self.conn.execute(
                "SELECT permission, password FROM players WHERE id = ? AND is_deleted = 0", (player_id,)
            ).fetchone()
            if row is None:
                raise ValueError("找不到這個使用者")
            dup = self.conn.execute(
                "SELECT 1 FROM players WHERE en_name = ? AND id != ?", (en_name, player_id)
            ).fetchone()
            if dup:
                raise ValueError(f"{en_name} 已經有人用了")
            typed = "" if keep_password else (password or "").strip()
            if password is not None and not keep_password and not typed:
                raise ValueError("暗號不能是空白")
            if typed and typed != row["password"]:
                new_password = typed
            elif permission != row["permission"] and not keep_password:
                new_password = role_passwords[permission]
            else:
                new_password = row["password"]
            # 管理者幫忙改了暗號＝不再是本人設的，（公布標籤起）下次登入要再改一次
            changed_flag = "password_changed = 0, " if new_password != row["password"] else ""
            self.conn.execute(
                f"UPDATE players SET {changed_flag}en_name = ?, animal = ?, permission = ?, password = ? WHERE id = ?",
                (en_name, animal, permission, new_password, player_id),
            )
            self.conn.commit()
        changed = "，暗號已更新" if new_password != row["password"] else ""
        print(f"[models] player updated: #{player_id} -> {en_name} ({animal}, {permission}){changed}")

    def delete_player(self, player_id: int) -> None:
        """Soft-delete a player and their gift; a gift they had claimed is released.

        Their login sessions stop working because player_by_token skips deleted players.
        """
        with self.lock:
            row = self.conn.execute(
                "SELECT en_name FROM players WHERE id = ? AND is_deleted = 0", (player_id,)
            ).fetchone()
            if row is None:
                raise ValueError("找不到這個使用者")
            self.conn.execute(
                "DELETE FROM gift_hearts WHERE voter_id = ? OR gift_id = ? "
                "OR gift_id IN (SELECT id FROM players WHERE claimed_by = ?)",
                (player_id, player_id, player_id),
            )
            self.conn.execute(
                "UPDATE players SET claimed_by = NULL, claimed_at = NULL, label = NULL, labeled_at = NULL, "
                "description = NULL, described_at = NULL WHERE claimed_by = ?",
                (player_id,),
            )
            self.conn.execute(
                "UPDATE players SET is_deleted = 1, deleted_at = ? WHERE id = ?", (utc_now(), player_id)
            )
            self.conn.commit()
        print(f"[models] player deleted: {row['en_name']}")

    def list_players(self) -> list[sqlite3.Row]:
        """Return all active players in gift-wall order."""
        return self.conn.execute(
            "SELECT id, en_name, animal, gift_order, claimed_by, label, permission FROM players "
            "WHERE is_deleted = 0 ORDER BY gift_order"
        ).fetchall()

    def passwords_private(self) -> bool:
        """Return True from PRIVATE_PASSWORD_STAGE on: passwords are personal and hidden from admins."""
        stage = self.get_stage()
        keys = cms.STAGE_KEYS
        return stage in keys and keys.index(stage) >= keys.index(PRIVATE_PASSWORD_STAGE)

    def admin_players(self, viewer_id: int | None = None) -> list[dict[str, Any]]:
        """Return players for the admin page, alphabetical, with password, guess status and label.

        From PRIVATE_PASSWORD_STAGE on, every password except the viewer's own
        is left out (``password`` is None and ``masked`` is True).
        """
        private = self.passwords_private()
        rows = self.conn.execute(
            "SELECT p.id, p.en_name, p.animal, p.permission, p.password, g.label AS my_label, g.id AS my_gift "
            "FROM players p LEFT JOIN players g ON g.claimed_by = p.id AND g.is_deleted = 0 "
            "WHERE p.is_deleted = 0 ORDER BY p.en_name COLLATE NOCASE"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "en_name": r["en_name"],
                "animal": r["animal"],
                "admin": r["permission"] == "admin",
                "password": None if private and r["id"] != viewer_id else r["password"],
                "masked": private and r["id"] != viewer_id,
                "guessed": r["my_gift"] is not None,
                "label": r["my_label"],
            }
            for r in rows
        ]

    def is_admin(self, token: str | None) -> bool:
        """Return True when the session belongs to a player with admin permission."""
        player = self.player_by_token(token) if token else None
        return player is not None and player["permission"] == "admin"

    def get_setting(self, key: str, default: str) -> str:
        """Return a settings value, or ``default`` when it has never been set."""
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ? AND is_deleted = 0", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_user_password(self, token: str, password: str) -> int:
        """Set every non-admin's password at once (admins only); returns how many were changed.

        The value is also saved as settings.user_password, so players added or
        demoted later get the same password. Everyone it overwrites counts as
        not having set their own password any more. Raises PermissionError for
        non-admins, ValueError for a blank password and RuntimeError from
        PRIVATE_PASSWORD_STAGE on (it would wipe everyone's own password).
        """
        password = password.strip()
        if not password:
            raise ValueError("暗號不能是空白")
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None or player["permission"] != "admin":
                raise PermissionError("只有管理者可以使用")
            if self.passwords_private():
                raise RuntimeError("公布標籤之後大家都有自己的暗號，不能再一次全改")
            cur = self.conn.execute(
                "UPDATE players SET password = ?, password_changed = 0 WHERE permission = 'user' AND is_deleted = 0",
                (password,),
            )
            self.conn.execute(
                "INSERT INTO settings (key, value, updated_at, updated_by) VALUES ('user_password', ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at, "
                "updated_by = excluded.updated_by",
                (password, utc_now(), player["id"]),
            )
            self.conn.commit()
        print(f"[models] user password set for {cur.rowcount} players by {player['en_name']}")
        return cur.rowcount

    def get_stage(self) -> str:
        """Return the current activity stage key."""
        row = self.conn.execute("SELECT value FROM settings WHERE key = 'stage' AND is_deleted = 0").fetchone()
        return row["value"] if row else "seating"

    def missing_for_stage(self, stage: str, allowed: list[str]) -> tuple[str, list[str]] | None:
        """Return who is not ready to move into ``stage``: ("label" | "description", names), or None.

        From the reveal stage on, every player needs a claimed gift with a
        label (players who have not found their gift count as missing). From
        the exchange stage on, every gift also needs a description. Names are
        sorted alphabetically.
        """
        idx = allowed.index(stage)
        checks = [
            ("label", "reveal", "g.label IS NULL"),
            ("description", "exchange", "g.description IS NULL OR g.description = ''"),
        ]
        for kind, from_stage, missing_sql in checks:
            if from_stage not in allowed or idx < allowed.index(from_stage):
                continue
            rows = self.conn.execute(
                "SELECT p.en_name FROM players p "
                "LEFT JOIN players g ON g.claimed_by = p.id AND g.is_deleted = 0 "
                f"WHERE p.is_deleted = 0 AND (g.id IS NULL OR {missing_sql}) "
                "ORDER BY p.en_name COLLATE NOCASE"
            ).fetchall()
            if rows:
                return kind, [r["en_name"] for r in rows]
        return None

    def set_stage(self, token: str, stage: str, allowed: list[str]) -> tuple[str, dict[str, Any]]:
        """Switch the activity stage (admins only); returns (ok / forbidden / invalid / incomplete, detail).

        Moving forward is refused with "incomplete" while someone has no label
        (for reveal and later) or no description (for exchange and later);
        detail then holds {"missing": kind, "names": [...]}. Going back is
        always allowed.

        Entering the exchange stage from another stage reshuffles the draw
        order, seeded with the switch time (yyyymmddhhmm), so going back and
        entering again gives a new order.

        Every real switch (forward or back) logs everyone out, the admin who
        switched included, so each player starts again from the login page.
        """
        if stage not in allowed:
            return "invalid", {}
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None or player["permission"] != "admin":
                return "forbidden", {}
            before = self.get_stage()
            forward = before not in allowed or allowed.index(stage) > allowed.index(before)
            if forward:
                missing = self.missing_for_stage(stage, allowed)
                if missing is not None:
                    print(f"[models] stage -> {stage} refused: {len(missing[1])} missing {missing[0]}")
                    return "incomplete", {"missing": missing[0], "names": missing[1]}
            self.conn.execute(
                "UPDATE settings SET value = ?, updated_at = ?, updated_by = ? WHERE key = 'stage'",
                (stage, utc_now(), player["id"]),
            )
            self.conn.commit()
            if stage == EXCHANGE_STAGE and before != EXCHANGE_STAGE:
                self._shuffle_draw_order(None, player["id"])
                self._reset_exchange()  # 重新進入交換禮物＝整局重來
            if stage != before:
                self._logout_all()
        print(f"[models] stage -> {stage} by {player['en_name']}")
        return "ok", {}

    def roster_names(self) -> list[str]:
        """Return all player names in alphabetical order, for the login drop-down."""
        rows = self.conn.execute(
            "SELECT en_name FROM players WHERE is_deleted = 0 ORDER BY en_name COLLATE NOCASE"
        ).fetchall()
        return [r["en_name"] for r in rows]

    def login(self, en_name: str, password: str) -> str | None:
        """Check the password and return a new session token, or None on failure."""
        with self.lock:
            row = self.conn.execute(
                "SELECT id, password FROM players WHERE en_name = ? AND is_deleted = 0", (en_name,)
            ).fetchone()
            if row is None or row["password"] != password:
                print(f"[models] login failed: {en_name}")
                return None
            token = secrets.token_urlsafe(24)
            self.conn.execute(
                "INSERT INTO sessions (token, player_id, created_at) VALUES (?, ?, ?)", (token, row["id"], utc_now())
            )
            self.conn.commit()
        print(f"[models] login ok: {en_name}")
        return token

    def player_by_token(self, token: str) -> sqlite3.Row | None:
        """Return the player row for a session token."""
        return self.conn.execute(
            "SELECT p.* FROM sessions s JOIN players p ON p.id = s.player_id "
            "WHERE s.token = ? AND s.is_deleted = 0 AND p.is_deleted = 0",
            (token,),
        ).fetchone()

    def _logout_all(self) -> None:
        """End every login session (soft delete); caller holds the lock."""
        cur = self.conn.execute(
            "UPDATE sessions SET is_deleted = 1, deleted_at = ? WHERE is_deleted = 0", (utc_now(),)
        )
        self.conn.commit()
        self._token_ids.clear()
        self.practice.clear()
        print(f"[models] logged everyone out: {cur.rowcount} sessions")

    def must_change_password(self, token: str | None) -> bool:
        """Return True when this session's player must set their own password before playing.

        Only non-admins who still have the shared password, and only from
        PRIVATE_PASSWORD_STAGE on.
        """
        player = self.player_by_token(token) if token else None
        if player is None or player["permission"] != "user" or player["password_changed"]:
            return False
        return self.passwords_private()

    def change_password(self, token: str, password: str, confirm: str) -> str:
        """Set the caller's own password; returns ok / unknown / empty / mismatch.

        The two entries must match and must not be blank; nothing else is checked.
        """
        password, confirm = password.strip(), confirm.strip()
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None:
                return "unknown"
            if not password:
                return "empty"
            if password != confirm:
                return "mismatch"
            self.conn.execute(
                "UPDATE players SET password = ?, password_changed = 1 WHERE id = ?", (password, player["id"])
            )
            self.conn.commit()
        print(f"[models] password changed by {player['en_name']}")
        return "ok"

    def reset_password(self, player_id: int, role_passwords: dict[str, str]) -> str:
        """Put a player's password back to their role's default; returns the player's name.

        The player has to set their own password again at the next login (from
        PRIVATE_PASSWORD_STAGE on). Raises ValueError for an unknown player.
        """
        with self.lock:
            row = self.conn.execute(
                "SELECT en_name, permission FROM players WHERE id = ? AND is_deleted = 0", (player_id,)
            ).fetchone()
            if row is None:
                raise ValueError("找不到這個使用者")
            self.conn.execute(
                "UPDATE players SET password = ?, password_changed = 0 WHERE id = ?",
                (role_passwords[row["permission"]], player_id),
            )
            self.conn.commit()
        print(f"[models] password reset: {row['en_name']}")
        return row["en_name"]

    def state(self, token: str | None) -> dict[str, Any]:
        """Return the stage, the gift wall in display order, and the caller's own claim.

        During the seating stage only the caller's own gift carries its label;
        from the reveal stage on, every label is visible. Everyone always sees
        which gifts are claimed. Descriptions are private (only ``described``
        is shared) until DESCRIPTION_PUBLIC_STAGES, where every gift carries
        its description for the gift wall and spotlight.
        """
        with self.lock:
            stage = self.get_stage()
            exchange_started = stage == EXCHANGE_STAGE and self._current_round() is not None
            rows = self.conn.execute(
                "SELECT id, animal, claimed_by, label, description FROM players WHERE is_deleted = 0 ORDER BY gift_order"
            ).fetchall()
            player = self.player_by_token(token) if token else None
            my_id = player["id"] if player is not None else None
            feast_reply = None
            feast_messages = None
            if stage == FEAST_STAGE and my_id is not None:
                gift = self._feast_gift(my_id)
                if gift is not None:
                    feast_reply = {
                        "gift_id": gift["gift_id"],
                        "animal": gift["animal"],
                        "label": gift["label"],
                        "giver_name": gift["giver_name"],
                        "giver_animal": gift["giver_animal"],
                        "submitted": feast_reply_length(gift["reply_message"] or "") >= FEAST_REPLY_MIN,
                    }
                if feast_reply is None or feast_reply["submitted"]:
                    feast_messages = self._feast_messages()
            hearts = {}
            if stage == EXCHANGE_STAGE:
                hearts = {
                    row["gift_id"]: (row["total"], bool(row["mine"]))
                    for row in self.conn.execute(
                        "SELECT gift_id, COUNT(*) AS total, MAX(voter_id = ?) AS mine "
                        "FROM gift_hearts GROUP BY gift_id",
                        (my_id,),
                    )
                }
        reveal_labels = stage != "seating"
        public_desc = stage in DESCRIPTION_PUBLIC_STAGES
        # 公布標籤階段：描述內容只回給寫的人，其他人只知道寫了沒（寫好的禮物跳得比較快）
        # 交換禮物起：描述公開，聚光燈下的禮物用講話框顯示
        gifts = []
        for r in rows:
            gift = {
                "gift_id": r["id"],
                "animal": r["animal"],
                "claimed": r["claimed_by"] is not None,
                "label": r["label"] if reveal_labels or (my_id is not None and r["claimed_by"] == my_id) else None,
                "described": bool(r["description"]),
            }
            if public_desc:
                gift["description"] = r["description"]
            if stage == EXCHANGE_STAGE:
                gift["heart_count"], gift["hearted"] = hearts.get(r["id"], (0, False))
            gifts.append(gift)
        me: dict[str, Any] | None = None
        if player is not None:
            mine = next((r for r in rows if r["claimed_by"] == player["id"]), None)
            me = {
                "name": player["en_name"],
                "gift_id": mine["id"] if mine else None,
                "animal": mine["animal"] if mine else None,
                "label": mine["label"] if mine else None,
                "description": mine["description"] if mine else None,
                "is_admin": player["permission"] == "admin",
            }
        return {
            "stage": stage, "exchange_started": exchange_started, "gifts": gifts, "me": me,
            "feast_reply": feast_reply, "feast_messages": feast_messages,
        }

    def _feast_gift(self, sender_id: int) -> sqlite3.Row | None:
        """Find the player's final gift and the person who brought it."""
        return self.conn.execute(
            "SELECT g.id AS gift_id, g.animal, g.label, giver.id AS giver_id, giver.en_name AS giver_name, "
            "giver.animal AS giver_animal, reply.message AS reply_message FROM players g "
            "JOIN players giver ON giver.id = g.claimed_by AND giver.is_deleted = 0 "
            "LEFT JOIN feast_replies reply ON reply.gift_id = g.id AND reply.sender_id = g.winner_id "
            "AND reply.giver_id = giver.id WHERE g.winner_id = ? AND g.is_deleted = 0",
            (sender_id,),
        ).fetchone()

    def _feast_messages(self) -> list[dict[str, Any]]:
        """List valid notes for the current exchange's final gift assignments."""
        rows = self.conn.execute(
            "SELECT sender.animal AS sender_animal, sender.en_name AS sender_name, "
            "giver.animal AS giver_animal, giver.en_name AS giver_name, reply.message "
            "FROM feast_replies reply "
            "JOIN players gift ON gift.id = reply.gift_id AND gift.is_deleted = 0 "
            "AND gift.winner_id = reply.sender_id AND gift.claimed_by = reply.giver_id "
            "JOIN players sender ON sender.id = reply.sender_id AND sender.is_deleted = 0 "
            "JOIN players giver ON giver.id = reply.giver_id AND giver.is_deleted = 0 "
            "ORDER BY reply.created_at, reply.gift_id"
        )
        return [dict(row) for row in rows if feast_reply_length(row["message"]) >= FEAST_REPLY_MIN]

    def submit_feast_reply(self, token: str, gift_id: int, message: str) -> str:
        """Save the recipient's required note once for this gift and giver."""
        text = " ".join(message.splitlines()).strip()
        if feast_reply_length(text) < FEAST_REPLY_MIN:
            return "too_short"
        if len(text) > FEAST_REPLY_MAX:
            return "too_long"
        with self.lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            player = self.player_by_token(token) if token else None
            if player is None:
                return "unknown"
            if self.get_stage() != FEAST_STAGE:
                return "locked"
            gift = self._feast_gift(player["id"])
            if gift is None or gift["gift_id"] != gift_id:
                return "wrong_gift"
            if feast_reply_length(gift["reply_message"] or "") >= FEAST_REPLY_MIN:
                return "ok"
            self.conn.execute(
                "INSERT INTO feast_replies (gift_id, sender_id, giver_id, message, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(gift_id, sender_id, giver_id) DO UPDATE SET "
                "message = excluded.message, created_at = excluded.created_at",
                (gift_id, player["id"], gift["giver_id"], text, utc_now()),
            )
        return "ok"

    def set_gift_heart(self, token: str, gift_id: int, liked: bool) -> str:
        """Set a player's heart while the gift wall is waiting for the exchange to start."""
        with self.lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            player = self.player_by_token(token) if token else None
            if player is None:
                return "unknown"
            if self.get_stage() != EXCHANGE_STAGE or self._current_round() is not None:
                return "locked"
            gift = self.conn.execute(
                "SELECT claimed_by FROM players WHERE id = ? AND is_deleted = 0", (gift_id,)
            ).fetchone()
            if gift is None or gift["claimed_by"] is None:
                return "unavailable"
            voter = player["id"]
            if gift["claimed_by"] == voter:
                return "own_gift"
            if not liked:
                self.conn.execute("DELETE FROM gift_hearts WHERE voter_id = ? AND gift_id = ?", (voter, gift_id))
                return "ok"
            votes = self.conn.execute("SELECT gift_id FROM gift_hearts WHERE voter_id = ?", (voter,)).fetchall()
            if any(row["gift_id"] == gift_id for row in votes):
                return "ok"
            if len(votes) >= GIFT_HEART_LIMIT:
                return "limit"
            self.conn.execute("INSERT INTO gift_hearts (voter_id, gift_id) VALUES (?, ?)", (voter, gift_id))
            return "ok"

    def set_description(self, token: str, text: str) -> str:
        """Set the description on the caller's gift; returns ok / unknown / empty / too_long / not_claimed / locked.

        Allowed in DESCRIBE_STAGES only, and may be changed any number of
        times there. Leading and trailing spaces are trimmed.
        """
        text = text.strip()
        if not text:
            return "empty"
        if len(text) > DESCRIPTION_MAX:
            return "too_long"
        with self.lock:
            player = self.player_by_token(token)
            if player is None:
                return "unknown"
            if self.get_stage() not in DESCRIBE_STAGES:
                return "locked"
            cur = self.conn.execute(
                "UPDATE players SET description = ?, described_at = ? WHERE claimed_by = ? AND is_deleted = 0",
                (text, utc_now(), player["id"]),
            )
            self.conn.commit()
        if cur.rowcount == 0:
            return "not_claimed"
        print(f"[models] description set: {player['en_name']} ({len(text)} chars)")
        return "ok"

    def set_label(self, token: str, label: str, allowed: list[str]) -> str:
        """Set the label on the gift the caller claimed; returns ok / invalid / not_claimed / unknown / locked."""
        if label not in allowed:
            return "invalid"
        with self.lock:
            player = self.player_by_token(token)
            if player is None:
                return "unknown"
            if self.get_stage() != "seating":
                return "locked"
            cur = self.conn.execute(
                "UPDATE players SET label = ?, labeled_at = ? WHERE claimed_by = ?", (label, utc_now(), player["id"])
            )
            self.conn.commit()
        if cur.rowcount == 0:
            return "not_claimed"
        print(f"[models] label set: {player['en_name']} -> {label}")
        return "ok"

    def guess(self, token: str, gift_id: int) -> str:
        """Try to claim a gift; returns correct / wrong / taken / already / unknown / locked."""
        with self.lock:
            player = self.player_by_token(token)
            if player is None:
                return "unknown"
            if self.get_stage() != "seating":
                return "locked"
            done =self.conn.execute("SELECT 1 FROM players WHERE claimed_by = ?", (player["id"],)).fetchone()
            if done:
                return "already"
            gift = self.conn.execute(
                "SELECT animal, claimed_by FROM players WHERE id = ? AND is_deleted = 0", (gift_id,)
            ).fetchone()
            if gift is None:
                return "unknown"
            if gift["claimed_by"] is not None:
                return "taken"
            if gift["animal"] != player["animal"]:
                print(f"[models] guess wrong: {player['en_name']} -> {gift['animal']}")
                return "wrong"
            self.conn.execute(
                "UPDATE players SET claimed_by = ?, claimed_at = ? WHERE id = ?", (player["id"], utc_now(), gift_id)
            )
            self.conn.commit()
        print(f"[models] guess correct: {player['en_name']} is {gift['animal']}")
        return "correct"

    # ---------- 交換禮物遊戲：回合、候選人、爭奪 ----------
    # 聚光燈每到一份禮物開一個回合，倒數 round_sec 秒；回合結束才決定得主（小遊戲完成前先用暫代規則）。
    # 回合推進不靠背景執行緒：每次有人讀狀態或動作時先 _tick()，過期的回合一次結算並開下一回合。

    def clock(self) -> float:
        """Return the current epoch seconds; tests replace this to fake time."""
        return time.time()

    def _reset_exchange(self) -> None:
        """Clear rounds, challengers and winners, and refill everyone's tickets; caller holds the lock."""
        now = utc_now()
        self.conn.execute("UPDATE exchange_transfers SET is_deleted = 1, deleted_at = ? WHERE is_deleted = 0", (now,))
        self.conn.execute("UPDATE exchange_challengers SET is_deleted = 1, deleted_at = ? WHERE is_deleted = 0", (now,))
        self.conn.execute("UPDATE exchange_rounds SET is_deleted = 1, deleted_at = ? WHERE is_deleted = 0", (now,))
        self.conn.execute("UPDATE players SET winner_id = NULL, won_at = NULL, tickets = ?", (self.start_tickets,))
        self.conn.commit()
        self.battle, self.battle_round_id = None, None
        print("[models] exchange reset")

    def _current_round(self) -> sqlite3.Row | None:
        """Return the latest round of the current exchange, open or closed."""
        return self.conn.execute(
            "SELECT * FROM exchange_rounds WHERE is_deleted = 0 ORDER BY round_no DESC LIMIT 1"
        ).fetchone()

    def _next_gift(self) -> int | None:
        """Return the next gift in draw order that has not had a round yet, or None when all are done."""
        row = self.conn.execute(
            "SELECT id FROM players WHERE is_deleted = 0 "
            "AND id NOT IN (SELECT gift_id FROM exchange_rounds WHERE is_deleted = 0) "
            "ORDER BY draw_order IS NULL, draw_order, gift_order LIMIT 1"
        ).fetchone()
        return row["id"] if row else None

    def _has_won(self, player_id: int) -> bool:
        """Return True when the player already got a gift in this exchange."""
        row = self.conn.execute(
            "SELECT 1 FROM players WHERE winner_id = ? AND is_deleted = 0 LIMIT 1", (player_id,)
        ).fetchone()
        return row is not None

    def _eligible_ids(self, gift_id: int) -> list[int]:
        """Return players who may hold this gift: active, not its owner (claimer), and without a gift yet."""
        rows = self.conn.execute(
            "SELECT p.id FROM players p WHERE p.is_deleted = 0 "
            "AND p.id IS NOT (SELECT claimed_by FROM players WHERE id = ?) "
            "AND NOT EXISTS (SELECT 1 FROM players g WHERE g.winner_id = p.id AND g.is_deleted = 0) "
            "ORDER BY p.id",
            (gift_id,),
        ).fetchall()
        return [r["id"] for r in rows]

    def _open_round(self, gift_id: int, start_epoch: float, round_no: int) -> None:
        """Open a round for ``gift_id`` and draw its candidate at random; caller holds the lock."""
        eligible = self._eligible_ids(gift_id)
        candidate = secrets.SystemRandom().choice(eligible) if eligible else None
        ends_epoch = start_epoch + self.round_sec
        self.conn.execute(
            "INSERT INTO exchange_rounds (round_no, gift_id, candidate_id, started_at, ends_at, ends_epoch, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
            (round_no, gift_id, candidate, epoch_to_utc(start_epoch), epoch_to_utc(ends_epoch), ends_epoch, utc_now()),
        )
        self.conn.commit()
        print(f"[models] exchange round {round_no} opened ({len(eligible)} eligible)")

    def _active_challengers(self, round_id: int) -> list[int]:
        """Return the player ids still in the contest for a round, in join order."""
        rows = self.conn.execute(
            "SELECT player_id FROM exchange_challengers WHERE round_id = ? AND is_deleted = 0 ORDER BY id",
            (round_id,),
        ).fetchall()
        return [r["player_id"] for r in rows]

    def _pool(self, rnd: sqlite3.Row) -> list[int]:
        """Return the round's contestants: the candidate (if any) followed by the challengers in join order."""
        head = [rnd["candidate_id"]] if rnd["candidate_id"] is not None else []
        return head + self._active_challengers(rnd["id"])

    def _log_transfer(
        self, round_id: int, gift_id: int, from_id: int | None, to_id: int | None, how: str, rank: int | None = None
    ) -> None:
        """Append one hand-over of a gift to exchange_transfers; caller holds the lock and commits."""
        self.conn.execute(
            "INSERT INTO exchange_transfers (round_id, gift_id, from_id, to_id, how, rank, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (round_id, gift_id, from_id, to_id, how, rank, utc_now()),
        )

    def _pass_on(self, gift_id: int, from_id: int, order: list[int], round_id: int, at_epoch: float) -> int | None:
        """Hand the winner's previous gift down the round's ranking; returns who got it (None = nobody).

        依排名往下找第一位：不是電腦（id < 0）、不是得主、手上沒禮物、也不是這份禮物的主人。
        排名裡找不到人時，從全場沒禮物的人隨機挑一位保底；還是沒有就讓這份禮物沒人拿著。
        Caller holds the lock and commits.
        """
        owner = self.conn.execute("SELECT claimed_by FROM players WHERE id = ?", (gift_id,)).fetchone()
        owner_id = owner["claimed_by"] if owner else None
        to_id, how, rank = None, "pass", None
        for i, pid in enumerate(order):
            if pid is None or pid < 0 or pid == from_id or pid == owner_id or self._has_won(pid):
                continue
            to_id, rank = pid, i + 1
            break
        if to_id is None:
            spare = [
                r["id"]
                for r in self.conn.execute(
                    "SELECT p.id FROM players p WHERE p.is_deleted = 0 AND p.id IS NOT ? AND p.id != ? "
                    "AND NOT EXISTS (SELECT 1 FROM players g WHERE g.winner_id = p.id AND g.is_deleted = 0)",
                    (owner_id, from_id),
                )
            ]
            to_id = secrets.SystemRandom().choice(spare) if spare else None
            how = "pass_random"
        self.conn.execute(
            "UPDATE players SET winner_id = ?, won_at = ? WHERE id = ?",
            (to_id, epoch_to_utc(at_epoch) if to_id is not None else None, gift_id),
        )
        self._log_transfer(round_id, gift_id, from_id, to_id, how, rank)
        print(f"[models] gift {gift_id} passed on: {how}, rank {rank}, to {to_id}")
        return to_id

    def _close_round(
        self,
        rnd: sqlite3.Row,
        winner: int | None,
        how: str,
        at_epoch: float,
        result: str | None = None,
        order: list[int] | None = None,
    ) -> None:
        """Record the round's winner on the gift and close the round; caller holds the lock.

        得主手上原本就有禮物時，換成這份新禮物，舊的那份依 ``order``（本回合排名的 id）順移下去。
        """
        if winner is not None:
            prev = self.conn.execute(
                "SELECT id FROM players WHERE winner_id = ? AND is_deleted = 0 AND id != ?", (winner, rnd["gift_id"])
            ).fetchone()
            self.conn.execute(
                "UPDATE players SET winner_id = ?, won_at = ? WHERE id = ?", (winner, epoch_to_utc(at_epoch), rnd["gift_id"])
            )
            self._log_transfer(rnd["id"], rnd["gift_id"], None, winner, how)
            if prev is not None:
                self._pass_on(prev["id"], winner, order or [], rnd["id"], at_epoch)
        self.conn.execute(
            "UPDATE exchange_rounds SET status = 'closed', winner_id = ?, resolved_by = ?, game_result = ? WHERE id = ?",
            (winner, how, result, rnd["id"]),
        )
        self.conn.commit()
        print(f"[models] exchange round {rnd['round_no']} closed: {how}")

    def _end_contest(self, rnd: sqlite3.Row) -> float | None:
        """Handle a round whose countdown ran out; returns when the next round starts, or None while a game runs.

        兩人以上（候選人＋挑戰者）→ 進小遊戲；只有一人 → 直接給他；沒人 → 沒有得主。
        Challengers' tickets were taken when they joined and are not refunded.
        """
        pool = self._pool(rnd)
        if len(pool) >= 2:
            self.conn.execute(
                "UPDATE exchange_rounds SET status = 'game', game_epoch = ? WHERE id = ?", (rnd["ends_epoch"], rnd["id"])
            )
            self.conn.commit()
            self._start_battle(rnd["id"], pool, rnd["ends_epoch"])
            return None
        if pool:
            how = "candidate" if pool[0] == rnd["candidate_id"] else "random"
            self._close_round(rnd, pool[0], how, rnd["ends_epoch"])
        else:
            self._close_round(rnd, None, "nobody", rnd["ends_epoch"])
        return rnd["ends_epoch"]

    def _start_battle(self, round_id: int, pool: list[int], game_epoch: float) -> None:
        """Create the in-memory minigame for a round; caller holds the lock."""
        marks = ",".join("?" * len(pool))
        rows = {
            r["id"]: r for r in self.conn.execute(f"SELECT id, en_name, label FROM players WHERE id IN ({marks})", pool)
        }
        players = [{"id": pid, "name": rows[pid]["en_name"], "label": rows[pid]["label"]} for pid in pool if pid in rows]
        kind = self.game_mode if self.game_mode in cms.MINIGAMES else secrets.SystemRandom().choice(list(cms.MINIGAMES))
        prep_epoch = game_epoch + self.spin_sec  # 先轉盤，再進準備
        self.battle = self._make_battle(kind, players, prep_epoch, self.game_prep_sec)
        self.battle_kind = kind
        self.battle_spin_end = prep_epoch
        self.battle_round_id = round_id
        self.conn.execute("UPDATE exchange_rounds SET game_kind = ? WHERE id = ?", (kind, round_id))
        self.conn.commit()
        self._token_ids.clear()
        print(f"[models] minigame started: round {round_id}, {cms.MINIGAMES[kind]}, {len(players)} players")

    def _make_battle(
        self, kind: str, players: list[dict[str, Any]], prep_epoch: float, prep_sec: float, bots: int | None = None,
    ) -> StoneBattle | CountBattle | ClimbBattle | SpellBattle | MomBattle:
        """Create a minigame of ``kind``; ``bots`` None = the real exchange's setting (only counting has bots)."""
        extra: dict[str, Any] = {} if bots is None else {"bots": bots}
        if kind == "count":
            return CountBattle(players, prep_epoch, prep_sec, self.count_game_sec, self.count_bots if bots is None else bots)
        if kind == "climb":
            return ClimbBattle(players, prep_epoch, prep_sec, self.climb_game_sec, **extra)
        if kind == "spell":
            return SpellBattle(players, prep_epoch, prep_sec, self.spell_game_sec, **extra)
        if kind == "mom":
            return MomBattle(players, prep_epoch, prep_sec, self.mom_game_sec, **extra)
        return StoneBattle(players, prep_epoch, prep_sec, self.game_sec, self.game_hp, **extra)

    def _battle_for(self, rnd: sqlite3.Row) -> StoneBattle | CountBattle | None:
        """Return the in-memory minigame of a 'game' round, or None when it was lost (server restarted)."""
        return self.battle if self.battle is not None and self.battle_round_id == rnd["id"] else None

    def _settle_game(self, rnd: sqlite3.Row, now: float) -> float | None:
        """Close a 'game' round once its result has been shown; returns when the next round starts, or None.

        若伺服器在遊戲中重開（記憶體裡的對戰不見了），立刻改用隨機規則結算，流程不會卡住。
        """
        battle = self._battle_for(rnd)
        if battle is None:
            pool = self._pool(rnd)
            order = list(pool)
            secrets.SystemRandom().shuffle(order)  # 打亂後當排名，第一位得獎、其餘給順移用
            winner = order[0] if order else None
            print(f"[models] minigame of round {rnd['round_no']} lost (restart?), settled at random")
            self._close_round(rnd, winner, "random" if winner else "nobody", now, order=order)
            return now
        battle.advance(now)
        if battle.finished_at is None:
            return None
        reveal_end = battle.finished_at + self.game_reveal_sec
        if now < reveal_end:
            return None
        result = json.dumps(battle.ranking, ensure_ascii=False)
        order = [r["id"] for r in battle.ranking or []]
        self._close_round(rnd, battle.winner, "game", battle.finished_at, result, order)
        self.battle, self.battle_round_id, self.battle_kind = None, None, None
        return reveal_end

    def _tick(self) -> None:
        """Settle every expired round and open the next ones on schedule; caller holds the lock.

        The next round starts when the previous one ended (or its minigame's
        result finished showing), not when someone noticed, so a quiet server
        catches up correctly. Bounded for safety.
        """
        now = self.clock()
        for _ in range(1000):
            rnd = self._current_round()
            if rnd is None:
                return
            if rnd["status"] == "open":
                if now < rnd["ends_epoch"]:
                    return
                next_start = self._end_contest(rnd)
                if next_start is None:
                    continue  # 小遊戲剛建立，下一圈看它是否已經結束（伺服器很久沒人連線時）
            elif rnd["status"] == "game":
                next_start = self._settle_game(rnd, now)
                if next_start is None:
                    return
            else:
                return
            nxt = self._next_gift()
            if nxt is None:
                print("[models] exchange finished")
                return
            self._open_round(nxt, next_start, rnd["round_no"] + 1)

    def start_exchange(self, token: str) -> str:
        """Start the first round (admins only); returns ok / forbidden / locked / started / empty."""
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None or player["permission"] != "admin":
                return "forbidden"
            if self.get_stage() != EXCHANGE_STAGE:
                return "locked"
            if self._current_round() is not None:
                return "started"
            gift_id = self._next_gift()
            if gift_id is None:
                return "empty"
            self._open_round(gift_id, self.clock(), 1)
        print(f"[models] exchange started by {player['en_name']}")
        return "ok"

    def _join_block(self, player: sqlite3.Row, rnd: sqlite3.Row) -> str | None:
        """Return why the player cannot join this round's contest, or None when they can."""
        owner = self.conn.execute("SELECT claimed_by FROM players WHERE id = ?", (rnd["gift_id"],)).fetchone()
        challengers = self._active_challengers(rnd["id"])
        if owner is not None and owner["claimed_by"] == player["id"]:
            return "owner"
        if rnd["candidate_id"] == player["id"]:
            return "candidate"
        # 已經有禮物的人也能再用券搶下一份；搶到的話原本那份會順移給下一名
        if player["id"] in challengers:
            return "joined"
        if player["tickets"] <= 0:
            return "no_ticket"
        if len(challengers) >= self.max_challengers:
            return "full"
        return None

    def _open_round_for(self, token: str) -> tuple[sqlite3.Row | None, sqlite3.Row | None, str | None]:
        """Common checks for contest actions: (player, open round, error); caller holds the lock."""
        player = self.player_by_token(token) if token else None
        if player is None:
            return None, None, "unknown"
        if self.get_stage() != EXCHANGE_STAGE:
            return player, None, "locked"
        self._tick()
        rnd = self._current_round()
        if rnd is None or rnd["status"] != "open":
            return player, None, "no_round"
        return player, rnd, None

    def join_contest(self, token: str) -> str:
        """Join the contest for the gift under the spotlight, spending one ticket.

        Returns ok / unknown / locked / no_round / owner / candidate / joined / no_ticket / full.
        """
        with self.lock:
            player, rnd, err = self._open_round_for(token)
            if err:
                return err
            block = self._join_block(player, rnd)
            if block:
                return block
            self.conn.execute(
                "INSERT INTO exchange_challengers (round_id, player_id, joined_at) VALUES (?, ?, ?)",
                (rnd["id"], player["id"], utc_now()),
            )
            self.conn.execute("UPDATE players SET tickets = tickets - 1 WHERE id = ?", (player["id"],))
            self.conn.commit()
        print(f"[models] contest joined: {player['en_name']} (round {rnd['round_no']})")
        return "ok"

    def withdraw_contest(self, token: str) -> str:
        """Leave the contest before the countdown ends and get the ticket back.

        Returns ok / unknown / locked / no_round / not_joined.
        """
        with self.lock:
            player, rnd, err = self._open_round_for(token)
            if err:
                return err
            cur = self.conn.execute(
                "UPDATE exchange_challengers SET is_deleted = 1, deleted_at = ? "
                "WHERE round_id = ? AND player_id = ? AND is_deleted = 0",
                (utc_now(), rnd["id"], player["id"]),
            )
            if cur.rowcount == 0:
                return "not_joined"
            self.conn.execute("UPDATE players SET tickets = tickets + 1 WHERE id = ?", (player["id"],))
            self.conn.commit()
        print(f"[models] contest withdrawn: {player['en_name']} (round {rnd['round_no']})")
        return "ok"

    def _transfer_history(self, names: dict[int, str]) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
        """Return (passes by round_no, every drawn gift with its hand-over steps); caller holds the lock.

        - passes：這回合得主換禮物時，舊禮物順移給誰（給結果橫幅用）
        - gifts：抽過的禮物依第一次被抽到的回合排序，steps 是這份禮物每一次換人（沒人拿到的回合也列出）
        """
        rounds = {
            r["id"]: r
            for r in self.conn.execute(
                "SELECT id, round_no, gift_id, winner_id, resolved_by, game_result, game_kind "
                "FROM exchange_rounds WHERE is_deleted = 0 AND status = 'closed'"
            )
        }
        gift_rows = {
            r["id"]: r
            for r in self.conn.execute("SELECT id, animal, label, winner_id FROM players")
        }
        steps: dict[int, list[tuple[int, int, dict[str, Any]]]] = {}
        passes: dict[int, dict[str, Any]] = {}
        for t in self.conn.execute(
            "SELECT id, round_id, gift_id, from_id, to_id, how, rank FROM exchange_transfers "
            "WHERE is_deleted = 0 ORDER BY id"
        ):
            rnd = rounds.get(t["round_id"])
            if rnd is None:
                continue
            kind = rnd["game_kind"]
            step = {
                "round_no": rnd["round_no"],
                "how": t["how"],
                "from": names.get(t["from_id"]),
                "to": names.get(t["to_id"]),
                "rank": t["rank"],
                "game_name": cms.MINIGAMES.get(kind) if kind else None,
                "game": kind,
                "ranking": json.loads(rnd["game_result"]) if t["how"] == "game" and rnd["game_result"] else None,
            }
            steps.setdefault(t["gift_id"], []).append((rnd["round_no"], t["id"], step))
            if t["how"] in ("pass", "pass_random"):
                g = gift_rows.get(t["gift_id"])
                passes[rnd["round_no"]] = {
                    "from": step["from"],
                    "to": step["to"],
                    "rank": t["rank"],
                    "animal": g["animal"] if g else None,
                    "label": g["label"] if g else None,
                }
        first_round: dict[int, int] = {}
        for rnd in rounds.values():
            gid = rnd["gift_id"]
            first_round[gid] = min(first_round.get(gid, rnd["round_no"]), rnd["round_no"])
            if rnd["winner_id"] is None:
                steps.setdefault(gid, []).append((rnd["round_no"], 0, {
                    "round_no": rnd["round_no"], "how": "nobody", "from": None, "to": None, "rank": None,
                    "game_name": None, "game": None, "ranking": None,
                }))
        gifts = []
        for gid in sorted(first_round, key=lambda g: first_round[g]):
            g = gift_rows.get(gid)
            gifts.append({
                "gift_id": gid,
                "animal": g["animal"] if g else None,
                "label": g["label"] if g else None,
                "holder": names.get(g["winner_id"]) if g else None,
                "steps": [s for _, _, s in sorted(steps.get(gid, []), key=lambda x: (x[0], x[1]))],
            })
        return passes, gifts

    def exchange_state(self, token: str | None) -> dict[str, Any]:
        """Return the exchange game for the spotlight page.

        Public: the current round (gift, countdown, candidate's name, the
        challengers in join order, and the minigame's timing once it starts)
        and every settled gift with its winner. The future draw order is not
        included. ``round.phase`` is contest / prep / play / reveal.
        """
        with self.lock:
            if self.get_stage() == EXCHANGE_STAGE:
                self._tick()
            now = self.clock()
            names = {r["id"]: r["en_name"] for r in self.conn.execute("SELECT id, en_name FROM players")}
            rnd = self._current_round()
            is_open = rnd is not None and rnd["status"] == "open"
            in_game = rnd is not None and rnd["status"] == "game"
            challengers = self._active_challengers(rnd["id"]) if is_open or in_game else []
            pool = self._pool(rnd) if in_game else []
            round_info = None
            if is_open or in_game:
                round_info = {
                    "round_no": rnd["round_no"],
                    "gift_id": rnd["gift_id"],
                    "ends_epoch": rnd["ends_epoch"],
                    "candidate": names.get(rnd["candidate_id"]),
                    "challengers": len(challengers),
                    "challenger_names": [names.get(pid) for pid in challengers],  # 依加入順序
                    "max_challengers": self.max_challengers,
                    "phase": "contest",
                }
                battle = self._battle_for(rnd) if in_game else None
                if battle is not None and now < self.battle_spin_end:
                    # 轉盤中：大家都還不知道這局玩什麼（不送遊戲種類）
                    round_info.update({
                        "phase": "spin",
                        "participants": [names.get(pid) for pid in pool],
                        "spin_end": self.battle_spin_end,
                    })
                elif battle is not None:
                    phase = battle.phase(now)
                    round_info.update({
                        "phase": "reveal" if phase == "over" else phase,
                        "participants": [names.get(pid) for pid in pool],
                        "play_start": battle.play_start,
                        "play_end": battle.play_end,
                        "finished_at": battle.finished_at,
                        "reveal_end": None if battle.finished_at is None else battle.finished_at + self.game_reveal_sec,
                        "ranking": battle.ranking,
                        "game": self.battle_kind,
                        "game_name": cms.MINIGAMES.get(self.battle_kind),
                        # 公布用：報數遊戲第一名可能是電腦，禮物給最高分的真人
                        "winner_name": next(
                            (r["name"] for r in battle.ranking or [] if r["id"] == battle.winner), None
                        ),
                    })
            results = [
                {
                    "round_no": r["round_no"],
                    "gift_id": r["gift_id"],
                    "animal": r["animal"],
                    "label": r["label"],
                    "winner": names.get(r["winner_id"]),
                    "resolved_by": r["resolved_by"],
                    "ranking": json.loads(r["game_result"]) if r["game_result"] else None,
                    "game": r["game_kind"],
                    "game_name": cms.MINIGAMES.get(r["game_kind"]) if r["game_kind"] else None,
                }
                for r in self.conn.execute(
                    "SELECT r.round_no, r.gift_id, r.winner_id, r.resolved_by, r.game_result, r.game_kind, "
                    "g.animal, g.label "
                    "FROM exchange_rounds r JOIN players g ON g.id = r.gift_id "
                    "WHERE r.is_deleted = 0 AND r.status = 'closed' ORDER BY r.round_no"
                )
            ]
            passes, gifts = self._transfer_history(names)
            for r in results:
                r["passed"] = passes.get(r["round_no"])
            me: dict[str, Any] | None = None
            player = self.player_by_token(token) if token else None
            if player is not None:
                won = self.conn.execute(
                    "SELECT animal, label FROM players WHERE winner_id = ? AND is_deleted = 0", (player["id"],)
                ).fetchone()
                block = self._join_block(player, rnd) if is_open else "no_round"
                me = {
                    "name": player["en_name"],
                    "tickets": player["tickets"],
                    "max_tickets": self.start_tickets,
                    "joined": player["id"] in challengers,
                    "is_candidate": (is_open or in_game) and rnd["candidate_id"] == player["id"],
                    "in_game": player["id"] in pool,
                    "won": {"animal": won["animal"], "label": won["label"]} if won else None,
                    "can_join": block is None,
                    "reason": block,
                    "is_admin": player["permission"] == "admin",
                }
            return {
                "now": now,
                "round_sec": self.round_sec,
                "started": rnd is not None,
                "finished": rnd is not None and rnd["status"] == "closed",
                "round": round_info,
                "results": results,
                "gifts": gifts,
                "me": me,
                "minigames": [{"key": k, "name": n} for k, n in cms.MINIGAMES.items()],  # 轉盤上的格子
            }

    # ---------- 小遊戲：玩家操作（即時）與觀眾直播（延遲） ----------
    # 這兩個入口每秒會被打很多次，只碰記憶體裡的對戰，不讀寫 DB（token 有快取）。

    def _player_id(self, token: str) -> int | None:
        """Return the player id for a token, cached for the minigame's frequent calls."""
        pid = self._token_ids.get(token)
        if pid is None and token:
            with self.lock:
                row = self.player_by_token(token)
            if row is not None:
                pid = self._token_ids[token] = row["id"]
        return pid

    def _live_battle(
        self, pid: int, practice: bool,
    ) -> StoneBattle | CountBattle | ClimbBattle | SpellBattle | MomBattle | None:
        """Return the minigame this player is operating: their practice match, or the real one after the wheel."""
        if practice:
            run = self.practice.get(pid)
            return run["battle"] if run else None
        if self.battle is None or self.clock() < self.battle_spin_end:
            return None
        return self.battle

    # ---------- 試玩大廳：自己＋電腦，只在公布標籤階段、寫好禮物描述的人 ----------

    def _practice_block(self, player: sqlite3.Row) -> str | None:
        """Return why this player cannot practice (not_open / no_description), or None."""
        if self.get_stage() != PRACTICE_STAGE:
            return "not_open"
        row = self.conn.execute(
            "SELECT description FROM players WHERE claimed_by = ? AND is_deleted = 0", (player["id"],)
        ).fetchone()
        if row is None or not (row["description"] or "").strip():
            return "no_description"
        return None

    def practice_start(self, token: str, kind: str) -> str:
        """Start a practice match of ``kind`` against PRACTICE_BOTS computers; returns ok / unknown / invalid / not_open / no_description.

        A new start replaces the player's previous practice match.
        """
        if kind not in cms.MINIGAMES:
            return "invalid"
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None:
                return "unknown"
            block = self._practice_block(player)
            if block is not None:
                return block
            gift = self.conn.execute(
                "SELECT label FROM players WHERE claimed_by = ? AND is_deleted = 0", (player["id"],)
            ).fetchone()
            players = [{"id": player["id"], "name": player["en_name"], "label": gift["label"] if gift else None}]
            battle = self._make_battle(kind, players, self.clock(), cms.PRACTICE_PREP_SEC, cms.PRACTICE_BOTS)
            self.practice[player["id"]] = {"kind": kind, "battle": battle}
        print(f"[models] practice started: {player['en_name']}, {cms.MINIGAMES[kind]}")
        return "ok"

    def practice_state(self, token: str) -> tuple[str, dict[str, Any] | None]:
        """Return the caller's practice match shaped like exchange_state()'s round, so the minigame screens can reuse it.

        Returns (ok, data) or (unknown | not_open | no_description, None).
        ``data["round"]`` is None when no match was started yet.
        """
        with self.lock:
            player = self.player_by_token(token) if token else None
            if player is None:
                return "unknown", None
            block = self._practice_block(player)
            if block is not None:
                return block, None
            run = self.practice.get(player["id"])
            # 大廳備註「有 bug 回報給管理者」用的名單
            admins = [
                r["en_name"] for r in self.conn.execute(
                    "SELECT en_name FROM players WHERE permission = 'admin' AND is_deleted = 0 "
                    "ORDER BY en_name COLLATE NOCASE"
                )
            ]
        now = self.clock()
        round_info = None
        if run is not None:
            battle = run["battle"]
            battle.advance(now)  # 電腦要動、時間到要結算；真人沒在操作時也照樣推進
            phase = battle.phase(now)
            ranking = battle.ranking
            round_info = {
                "phase": "reveal" if phase == "over" else phase,
                "game": run["kind"],
                "game_name": cms.MINIGAMES[run["kind"]],
                "play_start": battle.play_start,
                "play_end": battle.play_end,
                "finished_at": battle.finished_at,
                "reveal_end": None,
                "ranking": ranking,
                "winner_name": ranking[0]["name"] if ranking else None,  # 試玩：第一名（可能是電腦）
            }
        return "ok", {
            "now": now,
            "round": round_info,
            "me": {"name": player["en_name"], "in_game": True},
            "admins": admins,
            "minigames": [{"key": k, "name": n} for k, n in cms.MINIGAMES.items()],
        }

    def minigame_input(
        self, token: str, x: float, y: float, fx: int, fy: int, throw: bool,
        seq: int | None = None, power: float = 0.5, practice: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Report a player's move/throw; returns (ok, live snapshot) / (unknown|no_game|not_player, None)."""
        pid = self._player_id(token)
        if pid is None:
            return "unknown", None
        battle = self._live_battle(pid, practice)
        if battle is None:
            return "no_game", None
        if not isinstance(battle, StoneBattle):
            return "not_player", None
        snap = battle.report(pid, x, y, fx, fy, throw, self.clock(), seq, power)
        if snap is None:
            return "not_player", None
        snap["me"] = pid
        return "ok", snap

    def minigame_count(self, token: str, n: int | None, practice: bool = False) -> tuple[str, dict[str, Any] | None]:
        """Call a number in the counting game (or poll when ``n`` is None); returns (ok, snapshot with result).

        Errors: (unknown | no_game | not_player, None).
        """
        pid = self._player_id(token)
        if pid is None:
            return "unknown", None
        battle = self._live_battle(pid, practice)
        if battle is None:
            return "no_game", None
        if not isinstance(battle, CountBattle):
            return "not_player", None
        snap = battle.call(pid, n, self.clock())
        if snap is None:
            return "not_player", None
        snap["me"] = pid
        return "ok", snap

    def minigame_climb(
        self, token: str, x: float, y: float, vy: float, grounded: bool, face: int, move: int,
        seq: int | None = None, have: int = 0, kick_ack: int = 0, land: tuple[float, float] | None = None, practice: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Report a climbing-game player's own position; returns (ok, live snapshot) / (unknown|no_game|not_player, None)."""
        pid = self._player_id(token)
        if pid is None:
            return "unknown", None
        battle = self._live_battle(pid, practice)
        if battle is None:
            return "no_game", None
        if not isinstance(battle, ClimbBattle):
            return "not_player", None
        snap = battle.report(pid, x, y, vy, grounded, face, move, self.clock(), seq, have, kick_ack, land)
        if snap is None:
            return "not_player", None
        snap["me"] = pid
        return "ok", snap

    def minigame_spell(
        self, token: str, word_id: int | None, keys: str, start: int | None = None, practice: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Type letters in the typing-spell game (or poll with ""); returns (ok, snapshot with results).

        Errors: (unknown | no_game | not_player, None).
        """
        pid = self._player_id(token)
        if pid is None:
            return "unknown", None
        battle = self._live_battle(pid, practice)
        if battle is None:
            return "no_game", None
        if not isinstance(battle, SpellBattle):
            return "not_player", None
        snap = battle.type(pid, word_id, keys, self.clock(), start)
        if snap is None:
            return "not_player", None
        snap["me"] = pid
        return "ok", snap

    def minigame_mom(
        self, token: str, hold: bool, spits: list[int], seq: int | None = None, practice: bool = False,
    ) -> tuple[str, dict[str, Any] | None]:
        """Report the right button (eating) and spit clicks in the Mom game; returns (ok, snapshot) or an error.

        Errors: (unknown | no_game | not_player, None).
        """
        pid = self._player_id(token)
        if pid is None:
            return "unknown", None
        battle = self._live_battle(pid, practice)
        if battle is None:
            return "no_game", None
        if not isinstance(battle, MomBattle):
            return "not_player", None
        snap = battle.report(pid, hold, spits, self.clock(), seq)
        if snap is None:
            return "not_player", None
        snap["me"] = pid
        return "ok", snap

    def minigame_watch(self, since: float) -> tuple[str, dict[str, Any] | None]:
        """Return buffered live frames newer than ``since`` for spectators; (no_game, None) when no game runs."""
        battle = self.battle
        if battle is None or self.clock() < self.battle_spin_end:
            return "no_game", None
        return "ok", battle.watch(self.clock(), since)
