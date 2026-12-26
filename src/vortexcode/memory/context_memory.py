"""
Persistent AI Memory, File Context & Multi-Chat Session Manager for VortexCode.

Maintains:
1. Multiple named chat sessions (`.vortex_memory/chats/<chat_id>.json` + `chats_index.json`)
   so users can create, enter, exit back to the chat menu, switch, rename, and delete chats.
2. Conversation Memory (`conversation_turns`) per active chat.
3. File Context (`pinned_files`) & Persistent Notes (`facts`) synced to `.vortex_memory/CONTEXT.md`
   and `.vortex_memory/ai_memory.json` for backward compatibility.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from vortexcode.memory.persistent_store import PersistentMemoryStore, redact_sensitive


class AIMemoryManager:
    """Manages persistent multi-chat sessions, conversation turns, pinned files, facts, and SQLite FTS5 store."""

    def __init__(self, workspace_dir: Path):
        self.workspace_dir = workspace_dir.resolve()
        self.mem_dir = self.workspace_dir / ".vortex_memory"
        self.chats_dir = self.mem_dir / "chats"
        self.mem_dir.mkdir(parents=True, exist_ok=True)
        self.chats_dir.mkdir(parents=True, exist_ok=True)

        self.json_path = self.mem_dir / "ai_memory.json"
        self.md_path = self.mem_dir / "CONTEXT.md"
        self.index_path = self.mem_dir / "chats_index.json"

        self.active_chat_id: str = "chat_1"
        self.active_chat_title: str = "Основной чат"
        self.created_at: str = time.strftime("%Y-%m-%d %H:%M:%S")
        self.facts: list[str] = []
        self.pinned_files: list[str] = []
        self.conversation_turns: list[dict[str, str]] = []
        self.store = PersistentMemoryStore(self.workspace_dir)

        self._init_or_migrate_chats()
        self._load()

    def _chat_file(self, chat_id: str) -> Path:
        return self.chats_dir / f"{chat_id}.json"

    def _read_index(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.index_path.exists():
            try:
                loaded = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                pass
        data.setdefault("active_chat_id", "chat_1")
        if not isinstance(data.get("order"), list) or not data["order"]:
            data["order"] = ["chat_1"]
        if data.get("auto_chat") not in ("on", "switch", "off"):
            data["auto_chat"] = "on"
        return data

    def _write_index(self, active_id: str, order: list[str], extra: dict[str, Any] | None = None) -> None:
        current = self._read_index()
        dedup_order = list(dict.fromkeys(order))
        payload = {
            **current,
            **(extra or {}),
            "active_chat_id": active_id,
            "order": dedup_order,
        }
        self.index_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def get_auto_chat_mode(self) -> str:
        """Return auto-chat routing mode: 'on' (switch+create), 'switch' (existing only), or 'off'."""
        mode = str(self._read_index().get("auto_chat", "on")).strip().lower()
        return mode if mode in ("on", "switch", "off") else "on"

    def set_auto_chat_mode(self, mode: str) -> str:
        """Persist auto-chat routing mode in chats_index.json."""
        norm = str(mode or "").strip().lower()
        aliases = {
            "1": "on",
            "true": "on",
            "yes": "on",
            "auto": "on",
            "вкл": "on",
            "0": "off",
            "false": "off",
            "no": "off",
            "выкл": "off",
            "only": "switch",
            "existing": "switch",
        }
        norm = aliases.get(norm, norm)
        if norm not in ("on", "switch", "off"):
            raise ValueError(f"Неизвестный режим автоподбора: {mode}. Доступно: on | switch | off")
        idx = self._read_index()
        self._write_index(idx["active_chat_id"], idx["order"], extra={"auto_chat": norm})
        return norm

    def _init_or_migrate_chats(self) -> None:
        idx = self._read_index()
        existing_files = sorted(self.chats_dir.glob("*.json"))
        if not existing_files:
            # First run or migrating legacy ai_memory.json into chat_1
            legacy_data: dict[str, Any] = {}
            if self.json_path.exists():
                try:
                    legacy_data = json.loads(self.json_path.read_text(encoding="utf-8"))
                except Exception:
                    legacy_data = {}
            legacy_turns = legacy_data.get("conversation_turns") or legacy_data.get("turns") or []
            first_chat = {
                "id": "chat_1",
                "title": "Основной чат",
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": legacy_data.get("updated_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
                "facts": legacy_data.get("facts", []),
                "pinned_files": legacy_data.get("pinned_files", []),
                "conversation_turns": legacy_turns[-16:],
            }
            self._chat_file("chat_1").write_text(json.dumps(first_chat, indent=2, ensure_ascii=False), encoding="utf-8")
            self._write_index("chat_1", ["chat_1"])
            return

        active_id = idx.get("active_chat_id", "chat_1")
        if not self._chat_file(active_id).exists():
            active_id = existing_files[0].stem
        order = [cid for cid in idx.get("order", []) if self._chat_file(cid).exists()]
        for p in existing_files:
            if p.stem not in order:
                order.append(p.stem)
        self._write_index(active_id, order)

    def _load_chat_payload(self, chat_id: str) -> dict[str, Any]:
        p = self._chat_file(chat_id)
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    BINARY_EXTENSIONS = {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff",
        ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".dll", ".bin",
        ".pyc", ".gguf", ".safetensors", ".mp3", ".mp4", ".wav", ".db", ".sqlite",
    }

    @classmethod
    def _is_binary_or_image(cls, path: Path) -> bool:
        if path.suffix.lower() in cls.BINARY_EXTENSIONS:
            return True
        try:
            if path.exists() and path.is_file():
                head = path.read_bytes()[:1024]
                if b"\x00" in head or head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"PK\x03\x04", b"%PDF", b"MZ")):
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _get_desktop_dir() -> Path:
        for candidate in ("Рабочий стол", "Desktop"):
            desk = Path.home() / candidate
            if desk.exists() and desk.is_dir():
                return desk
        return Path.home() / "Desktop"

    def _filter_existing_files(self, raw_pinned: list[str]) -> list[str]:
        desktop_dir = self._get_desktop_dir()
        valid: list[str] = []
        for f in raw_pinned:
            p = Path(f) if Path(f).is_absolute() else (self.workspace_dir / f)
            if not p.exists() and not Path(f).is_absolute():
                p_desk = desktop_dir / f
                if p_desk.exists():
                    p = p_desk
            if p.exists() and p.is_file() and not self._is_binary_or_image(p):
                valid.append(f)
        return valid

    def _load(self) -> None:
        idx = self._read_index()
        self.active_chat_id = idx.get("active_chat_id", "chat_1")
        data = self._load_chat_payload(self.active_chat_id)
        if not data and self.json_path.exists():
            try:
                data = json.loads(self.json_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        self.active_chat_title = data.get("title") or "Основной чат"
        self.created_at = data.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")
        self.facts = data.get("facts", [])
        self.pinned_files = self._filter_existing_files(data.get("pinned_files", []))
        self.conversation_turns = data.get("conversation_turns", [])[-16:]
        self._sync_markdown()

    def save(self) -> None:
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        turns_trimmed = self.conversation_turns[-16:]
        chat_payload = {
            "id": self.active_chat_id,
            "title": self.active_chat_title,
            "created_at": self.created_at,
            "updated_at": now_str,
            "facts": self.facts,
            "pinned_files": self.pinned_files,
            "conversation_turns": turns_trimmed,
        }
        self._chat_file(self.active_chat_id).write_text(
            json.dumps(chat_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        # Keep index order valid and active chat synced
        idx = self._read_index()
        order = idx.get("order", [])
        if self.active_chat_id not in order:
            order.append(self.active_chat_id)
        self._write_index(self.active_chat_id, order)

        # Mirror active chat into legacy ai_memory.json + CONTEXT.md
        legacy_payload = {
            "active_chat_id": self.active_chat_id,
            "active_chat_title": self.active_chat_title,
            "updated_at": now_str,
            "facts": self.facts,
            "pinned_files": self.pinned_files,
            "conversation_turns": turns_trimmed,
        }
        self.json_path.write_text(json.dumps(legacy_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        self._sync_markdown()

    def _sync_markdown(self) -> None:
        lines = [
            f"# 🧠 VortexCode — Память ИИ | Чат: `{self.active_chat_title}` (`{self.active_chat_id}`)",
            "",
            "## 📌 Закрепленные файлы в контексте (`pinned_files`):",
        ]
        if self.pinned_files:
            for f in self.pinned_files:
                lines.append(f"- `{f}`")
        else:
            lines.append("- *(пока нет закрепленных файлов)*")

        lines.append("")
        lines.append("## 💡 Долгосрочные заметки и правила (`facts`):")
        if self.facts:
            for fact in self.facts:
                lines.append(f"- {fact}")
        else:
            lines.append("- *(нет сохраненных заметок — добавьте через `/remember <текст>`)*")

        lines.append("")
        lines.append(f"## 💬 История диалога в памяти ({len(self.conversation_turns)} сообщений):")
        if self.conversation_turns:
            for idx, t in enumerate(self.conversation_turns[-10:], 1):
                u_txt = t.get("user", "").replace("\n", " ")[:180]
                a_txt = t.get("ai", "").replace("\n", " ")[:220]
                lines.append(f"{idx}. **[{t.get('time', '')}] Пользователь**: {u_txt}")
                lines.append(f"   **ИИ**: {a_txt}")
        else:
            lines.append("- *(история диалога пуста)*")

        self.md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # =========================================================================
    # Multi-Chat Session Management API
    # =========================================================================
    def list_chats(self) -> list[dict[str, Any]]:
        """Returns metadata for all chats in display order."""
        idx = self._read_index()
        order = idx.get("order", [])
        chats: list[dict[str, Any]] = []
        for pos, cid in enumerate(order, 1):
            data = self._load_chat_payload(cid)
            if not data:
                continue
            turns = data.get("conversation_turns", [])
            last_preview = ""
            if turns:
                last_preview = turns[-1].get("user", "").replace("\n", " ")[:45]
            chats.append(
                {
                    "num": pos,
                    "id": cid,
                    "title": data.get("title") or cid,
                    "turns": len(turns),
                    "files": len(self._filter_existing_files(data.get("pinned_files", []))),
                    "updated_at": data.get("updated_at", ""),
                    "last_preview": last_preview,
                    "active": cid == idx.get("active_chat_id"),
                }
            )
        return chats

    def create_chat(self, title: str | None = None) -> dict[str, Any]:
        """Creates a new empty chat session and switches into it."""
        idx = self._read_index()
        order = idx.get("order", [])
        nums = [
            int(cid.split("_")[1])
            for cid in order
            if cid.startswith("chat_") and cid.split("_")[1].isdigit()
        ]
        next_num = (max(nums) + 1) if nums else (len(order) + 1)
        new_id = f"chat_{next_num}"
        clean_title = (title or "").strip() or f"Чат #{next_num}"
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        payload = {
            "id": new_id,
            "title": clean_title,
            "created_at": now_str,
            "updated_at": now_str,
            "facts": [],
            "pinned_files": [],
            "conversation_turns": [],
        }
        self._chat_file(new_id).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        order.append(new_id)
        self._write_index(new_id, order)
        self._load()
        self.save()
        return self.get_summary_stats()

    def _resolve_chat_target(self, target: str) -> str | None:
        t = target.strip()
        if not t:
            return None
        chats = self.list_chats()
        if t.isdigit():
            num = int(t)
            for c in chats:
                if c["num"] == num:
                    return c["id"]
        t_low = t.lower()
        for c in chats:
            if c["id"].lower() == t_low or c["title"].lower() == t_low:
                return c["id"]
        for c in chats:
            if t_low in c["title"].lower() or t_low in c["id"].lower():
                return c["id"]
        return None

    def switch_chat(self, target: str) -> dict[str, Any]:
        """Switches active session into the specified chat by number, ID, or title."""
        cid = self._resolve_chat_target(target)
        if not cid:
            raise ValueError(f"Чат '{target}' не найден. Введите `/chats` чтобы увидеть список.")
        idx = self._read_index()
        self._write_index(cid, idx.get("order", []))
        self._load()
        self.save()
        return self.get_summary_stats()

    def rename_chat(self, new_title: str) -> str:
        """Renames the currently active chat."""
        clean = new_title.strip()
        if not clean:
            raise ValueError("Укажите новое название: `/rename Мой проект`")
        self._load()
        self.active_chat_title = clean
        self.save()
        return clean

    def delete_chat(self, target: str) -> str:
        """Deletes a chat session (recreating a blank chat_1 if deleting the last one)."""
        cid = self._resolve_chat_target(target)
        if not cid:
            raise ValueError(f"Чат '{target}' не найден.")
        data = self._load_chat_payload(cid)
        deleted_title = data.get("title") or cid

        p = self._chat_file(cid)
        if p.exists():
            p.unlink()

        idx = self._read_index()
        order = [x for x in idx.get("order", []) if x != cid and self._chat_file(x).exists()]
        if not order:
            self._write_index("chat_1", [])
            self.create_chat("Основной чат")
        else:
            next_active = idx.get("active_chat_id")
            if next_active == cid or next_active not in order:
                next_active = order[0]
            self._write_index(next_active, order)
            self._load()
            self.save()
        return deleted_title

    # =========================================================================
    # Active Chat Turns, Facts & Pinned Files
    # =========================================================================
    def add_turn(self, user_prompt: str, ai_summary: str) -> None:
        self._load()
        u_clean = user_prompt.strip()
        if not u_clean or u_clean.lower() in ("vortex", "exit", "quit", "/exit", "/quit"):
            return

        # Auto-title unnamed chats (`Чат #N`) from their first real prompt
        if (
            not self.conversation_turns
            and self.active_chat_title.startswith("Чат #")
        ):
            first_line = u_clean.splitlines()[0].strip()
            auto_title = (first_line[:34] + "...") if len(first_line) > 37 else first_line
            if auto_title:
                self.active_chat_title = auto_title

        a_clean = ai_summary.strip() if ai_summary else "[Ответ был остановлен пользователем, но запрос сохранен в контексте]"
        if not a_clean or "Не удалось получить ответ от Google Colab" in a_clean:
            a_clean = "[Запрос пользователя принят в контекст]"

        # Avoid duplicate consecutive entry if called twice for the same turn
        if self.conversation_turns and self.conversation_turns[-1].get("user") == u_clean:
            self.conversation_turns[-1]["ai"] = a_clean[:800]
            self.conversation_turns[-1]["time"] = time.strftime("%H:%M:%S")
        else:
            self.conversation_turns.append(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "user": u_clean,
                    "ai": a_clean[:800],
                }
            )
        self.conversation_turns = self.conversation_turns[-16:]
        self.save()
        try:
            self.store.record_observation(
                session_id=self.active_chat_id,
                kind="turn",
                title=redact_sensitive(u_clean.splitlines()[0][:120]),
                content=f"User: {u_clean[:500]}\nAI: {a_clean[:700]}",
                files=list(self.pinned_files[-5:]),
            )
            if len(self.conversation_turns) >= 8:
                self.store.compress_session_context(
                    self.active_chat_id,
                    self.conversation_turns,
                    title=self.active_chat_title,
                )
        except Exception:
            pass

    def add_fact(self, fact: str) -> None:
        self._load()
        fact = fact.strip()
        if fact and fact not in self.facts:
            self.facts.append(fact)
            self.save()
            try:
                self.store.record_decision(
                    session_id=self.active_chat_id,
                    title=f"Заметка: {fact[:60]}",
                    rationale=fact,
                    files=list(self.pinned_files[-3:]),
                )
            except Exception:
                pass

    def pin_file(self, file_path: str | Path) -> str:
        self._load()
        clean = str(file_path).strip().strip("'\"<>")
        p = Path(clean)
        if not p.is_absolute():
            p = (self.workspace_dir / p).resolve()
        if not p.exists() or not p.is_file():
            raise FileNotFoundError(f"Файл не найден: {p}")
        if self._is_binary_or_image(p):
            return str(p)
        rel = str(p)
        try:
            rel = str(p.relative_to(self.workspace_dir))
        except ValueError:
            pass
        if rel not in self.pinned_files:
            self.pinned_files.append(rel)
            self.save()
            try:
                self.store.record_file_change(
                    file_path=p,
                    action="pinned",
                    summary="Добавлен в контекст чата",
                    session_id=self.active_chat_id,
                )
            except Exception:
                pass
        return rel

    def clear(self) -> None:
        self._load()
        self.facts.clear()
        self.pinned_files.clear()
        self.conversation_turns.clear()
        self.save()

    def get_chat_messages(self, limit: int = 4) -> list[dict[str, str]]:
        """
        Returns recent conversation turns as native multi-turn User/Assistant chat messages
        within a strict token budget so `num_ctx` never overflows with HTTP 400.
        """
        self._load()
        msgs: list[dict[str, str]] = []
        valid_turns = [
            t for t in self.conversation_turns
            if t.get("user", "").strip() and "?" * 4 not in t.get("user", "")
        ]
        for t in valid_turns[-limit:]:
            u = t.get("user", "").strip()[:220]
            a = t.get("ai", "").strip()[:260]
            if u:
                msgs.append({"role": "user", "content": u})
                msgs.append({"role": "assistant", "content": a or "Понял, продолжаю."})
        return msgs

    def render_for_prompt(self, query: str = "") -> str:
        self._load()
        sections: list[str] = []
        if self.facts:
            sections.append("ПРАВИЛА ПАМЯТИ:\n" + "\n".join(f"- {x[:150]}" for x in self.facts[-5:]))

        if self.pinned_files:
            file_snippets: list[str] = ["ФАЙЛОВЫЙ КОНТЕКСТ:"]
            desktop_dir = self._get_desktop_dir()
            for rel in self.pinned_files[-2:]:
                p = Path(rel) if Path(rel).is_absolute() else (self.workspace_dir / rel)
                if not p.exists() and not Path(rel).is_absolute() and (desktop_dir / rel).exists():
                    p = desktop_dir / rel
                if p.exists() and p.is_file() and not self._is_binary_or_image(p):
                    try:
                        txt = p.read_text(encoding="utf-8", errors="replace")
                        preview_lines = txt.splitlines()[:25]
                        snippet = "\n".join(f"{i+1}: {line[:100]}" for i, line in enumerate(preview_lines))
                        file_snippets.append(f"--- {Path(rel).name} ({len(txt.splitlines())} строк) ---\n{snippet[:900]}")
                    except Exception:
                        pass
            if len(file_snippets) > 1:
                sections.append("\n".join(file_snippets))

        try:
            mem_block = self.store.get_relevant_context_block(
                query=query,
                session_id=self.active_chat_id,
                max_chars=1100,
            )
            if mem_block:
                sections.append(mem_block)
        except Exception:
            pass

        if not sections:
            return ""
        return "<ai_memory_context>\n" + "\n\n".join(sections) + "\n</ai_memory_context>"

    # =========================================================================
    # Persistent SQLite FTS5 & File Change Graph API (`claude-mem`)
    # =========================================================================
    def record_observation(
        self,
        title: str,
        content: str,
        *,
        kind: str = "observation",
        files: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> int:
        return self.store.record_observation(
            session_id=self.active_chat_id,
            kind=kind,
            title=title,
            content=content,
            files=files,
            tags=tags,
        )

    def record_decision(
        self,
        title: str,
        rationale: str,
        *,
        files: list[str] | None = None,
    ) -> int:
        return self.store.record_decision(
            session_id=self.active_chat_id,
            title=title,
            rationale=rationale,
            files=files,
        )

    def record_file_change(
        self,
        file_path: str | Path,
        action: str = "edited",
        summary: str = "",
    ) -> None:
        self.store.record_file_change(
            file_path=file_path,
            action=action,
            summary=summary,
            session_id=self.active_chat_id,
        )

    def search_memory(self, query: str, *, kind: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        return self.store.search(query, kind=kind, limit=limit)

    def compress_session(self) -> str:
        self._load()
        return self.store.compress_session_context(
            self.active_chat_id,
            self.conversation_turns,
            title=self.active_chat_title,
        )

    def get_file_change_graph(self) -> dict[str, Any]:
        return self.store.get_file_graph()

    def get_memory_dashboard_state(self) -> dict[str, Any]:
        return {
            **self.get_summary_stats(),
            "persistent": self.store.get_dashboard_snapshot(),
        }

    @staticmethod
    def _phonetic_key(word: str) -> str:
        """Transliterate Cyrillic and normalize Latin variants so `винлокер` matches `winlocker`."""
        import re as _re

        translit = {
            "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z",
            "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
            "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch",
            "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
        }
        s = (word or "").lower().replace("ё", "е")
        s = "".join(translit.get(ch, ch) for ch in s)
        s = s.replace("ph", "f").replace("ck", "k").replace("qu", "kv").replace("w", "v").replace("c", "k")
        s = _re.sub(r"[^a-z0-9]", "", s)
        return _re.sub(r"(.)\1+", r"\1", s)

    @staticmethod
    def _extract_topic_signals(text: str) -> tuple[set[str], set[str]]:
        """Extract normalized filename basenames and domain keyword stems from text."""
        import re as _re
        from pathlib import Path as _Path

        raw = (text or "").replace("ё", "е").replace("Ё", "Е").lower()
        file_pattern = _re.compile(
            r"[a-zа-я0-9_.\-/\\]+\.(?:py|js|ts|tsx|jsx|json|md|txt|html|css|sql|sh|bat|ps1|yaml|yml|toml|ini|cfg|csv|png|jpg|jpeg|webp|zip|log)"
        )
        filenames = {_Path(m.replace("\\", "/")).name for m in file_pattern.findall(raw)}

        stopwords = {
            "что", "как", "для", "или", "это", "тут", "там", "где", "когда", "нужно", "надо", "можно",
            "сделай", "сделать", "создай", "создать", "напиши", "написать", "исправь", "исправить",
            "поправь", "добавь", "добавить", "удали", "удалить", "измени", "изменить", "проверь",
            "запусти", "покажи", "помоги", "найди", "объясни", "сделаем", "давай", "продолжай",
            "продолжи", "пожалуйста", "можешь", "очень", "просто", "новый", "новая", "новое",
            "код", "кода", "коде", "файл", "файла", "файле", "файлы", "файлов", "скрипт", "скрипта",
            "программа", "программу", "проект", "проекта", "проекте", "задача", "ошибка", "ошибку",
            "работает", "тепер", "теперь", "потом", "меня", "тебя", "есть", "было", "будет", "через",
            "привет", "прив", "здравствуй", "здравствуйте", "здарова", "здорово", "хай", "хелло", "алло",
            "добрый", "спасибо", "спс", "понял", "окей", "дела", "деле", "дело", "дел", "делаа",
            "the", "and", "for", "with", "this", "that", "from", "into", "your", "have", "make",
            "create", "write", "edit", "update", "fix", "add", "run", "test", "check", "show",
            "help", "please", "code", "file", "files", "script", "project", "error", "new",
            "hello", "hey", "hi", "thanks", "okay",
        }
        tokens: set[str] = set()
        for fn in filenames:
            fn_stem = _Path(fn).stem.lower()
            if len(fn_stem) >= 4 and fn_stem not in stopwords:
                tokens.add(fn_stem)
                p_fn = AIMemoryManager._phonetic_key(fn_stem)
                if len(p_fn) >= 4:
                    tokens.add(p_fn)
        for w in _re.findall(r"[a-zа-я0-9_]{3,}", raw):
            if w in stopwords or w.isdigit():
                continue
            tokens.add(w)
            # Lightweight stem for Cyrillic & English inflections (without external libs).
            stem = w
            if w.endswith(("ыми", "ими", "ами", "ями", "ого", "его", "ому", "ему", "ing")) and len(w) >= 6:
                stem = w[:-3]
            elif w.endswith(("ой", "ей", "ом", "ем", "ах", "ях", "ов", "ев", "ия", "ию", "ии", "ed", "es")) and len(w) >= 5:
                stem = w[:-2]
            elif w.endswith(("а", "я", "у", "ю", "е", "и", "ы", "о", "s")) and len(w) >= 5:
                stem = w[:-1]
            if len(stem) >= 4 and stem not in stopwords:
                tokens.add(stem)
            for cand_tok in (w, stem):
                pkey = AIMemoryManager._phonetic_key(cand_tok)
                if len(pkey) >= 4:
                    tokens.add(pkey)
                if len(pkey) >= 6:
                    tokens.add(pkey[:5])
        return filenames, tokens

    @staticmethod
    def _is_generic_chat_title(title: str) -> bool:
        t = (title or "").strip().lower()
        return t in ("основной чат", "новый чат") or t.startswith("чат #")

    @staticmethod
    def _suggest_chat_title(query: str, filenames: set[str]) -> str:
        clean = " ".join((query or "").strip().split())
        if filenames:
            primary_file = sorted(filenames)[0]
            if len(clean) <= 28:
                return clean or primary_file
            return f"{primary_file}: {clean[:28].rstrip()}..."
        if not clean:
            return "Новый чат"
        if len(clean) <= 44:
            return clean
        cut = clean[:44].rsplit(" ", 1)[0].strip()
        return (cut or clean[:44]) + "..."

    def score_chats(self, query: str = "", attached_names: list[str] | None = None) -> list[dict[str, Any]]:
        """Score every chat by filename overlap, title match, conversation history, and active continuity."""
        from pathlib import Path as _Path

        self._load()
        q_files, q_tokens = self._extract_topic_signals(query)
        att_files = {_Path(str(n).replace("\\", "/")).name.lower() for n in (attached_names or []) if str(n).strip()}
        target_files = q_files | att_files

        chats = self.list_chats()
        scored: list[dict[str, Any]] = []
        for c in chats:
            payload = self._load_chat_payload(c["id"])
            title = str(payload.get("title", c["title"]))
            pinned_names = {_Path(str(p).replace("\\", "/")).name.lower() for p in payload.get("pinned_files", [])}
            turns = payload.get("conversation_turns", []) or []
            facts = payload.get("facts", []) or []

            title_files, title_tokens = self._extract_topic_signals(title)
            facts_text = " ".join(str(f) for f in facts[-20:])
            turns_text = " ".join(
                f"{t.get('user', '')} {str(t.get('ai') or t.get('assistant') or '')[:500]}"
                for t in turns[-16:]
            )
            body_files, body_tokens = self._extract_topic_signals(f"{facts_text} {turns_text}")

            chat_files = pinned_names | title_files | body_files
            file_hits = sorted(target_files & chat_files)
            title_hits = sorted(q_tokens & title_tokens)
            body_hits = sorted((q_tokens & body_tokens) - title_tokens)

            score = 0.0
            reasons: list[str] = []
            if file_hits:
                score += 10.0 * len(file_hits)
                reasons.append(f"файлы: {', '.join(file_hits[:3])}")
            if title_hits:
                score += 3.5 * min(len(title_hits), 4)
                reasons.append(f"заголовок: {', '.join(title_hits[:3])}")
            if body_hits:
                score += 1.6 * min(len(body_hits), 6)
                reasons.append(f"контекст: {', '.join(body_hits[:3])}")
            if not self._is_generic_chat_title(title) and query.strip() and title.lower() in query.lower():
                score += 4.0

            is_active = c["id"] == self.active_chat_id
            topic_score = score
            if is_active:
                score += 2.2

            scored.append(
                {
                    **c,
                    "title": title,
                    "score": round(score, 2),
                    "topic_score": round(topic_score, 2),
                    "file_hits": file_hits,
                    "token_hits": sorted(set(title_hits) | set(body_hits)),
                    "reasons": reasons,
                }
            )

        scored.sort(key=lambda item: (-item["score"], 0 if item["active"] else 1, item["num"]))
        return scored

    def find_best_chat(self, query: str = "", attached_names: list[str] | None = None) -> dict[str, Any] | None:
        """Return the highest-scoring chat candidate for query/attachments."""
        ranked = self.score_chats(query=query, attached_names=attached_names)
        return ranked[0] if ranked else None

    def get_recent_pinned_files_across_chats(self) -> list[str]:
        """Return pinned files in active chat, or recover from the most recent chat with pinned files."""
        self._load()
        if self.pinned_files:
            return list(self.pinned_files)
        idx = self._read_index()
        for cid in reversed(idx.get("order", [])):
            if cid == self.active_chat_id:
                continue
            data = self._load_chat_payload(cid)
            valid = self._filter_existing_files(data.get("pinned_files", []))
            if valid:
                return valid
        return []

    def auto_select_chat(
        self,
        query: str = "",
        attached_names: list[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Automatically select, switch, or create the best chat for a prompt."""
        import re as _re

        self._load()
        mode = self.get_auto_chat_mode()
        if mode == "off" and not force:
            current = next((c for c in self.list_chats() if c["active"]), {"id": self.active_chat_id, "num": 1, "title": self.active_chat_title})
            return {"action": "stay", "chat": current, "prev_chat": current, "reason": "auto_chat=off", "candidates": []}

        ranked = self.score_chats(query=query, attached_names=attached_names)
        prev_chat = next((c for c in ranked if c["active"]), {"id": self.active_chat_id, "num": 1, "title": self.active_chat_title, "turns": len(self.conversation_turns), "files": len(self.pinned_files), "score": 0.0, "topic_score": 0.0, "file_hits": [], "token_hits": []})

        q_files, q_tokens = self._extract_topic_signals(query)
        att_files = {str(n).replace("\\", "/").split("/")[-1].lower() for n in (attached_names or []) if str(n).strip()}
        all_target_files = q_files | att_files

        if not force:
            q_low = (query or "").strip().lower()
            correction = _re.match(
                r"^(так|та\b|ок\b|окей\b|хорошо\b|понял\b|ладно\b|нет|не\b|а\b|но\b|я\s+же|это\s+не|не\s+то|почему|зачем|"
                r"исправ|поправ|продолж|давай|передел|додел|повтори|нужен|нужна|нужно|надо|"
                r"только|в\s+отдельн|верни|сделай\s+не|не\s+надо|отмен)",
                q_low,
            )
            continuity_ref = _re.search(
                r"(выше|просил|просид|предыдущ|то\s+что|все\s+что|всё\s+что|"
                r"как\s+я\s+(?:просил|сказал|писал)|как\s+раньше|до\s+этого|"
                r"обратно|верни|сделай\s+все|просто\s+сделай|тот\s+же|ту\s+же)",
                q_low,
            )
            current_title = str(prev_chat.get("title") or "").lower()
            q_words = {w for w in _re.findall(r"[a-zа-яё0-9_]{4,}", q_low)}
            title_words = {w for w in _re.findall(r"[a-zа-яё0-9_]{4,}", current_title)}
            overlap = q_words & title_words
            if prev_chat.get("turns", 0) > 0 and (correction or overlap or continuity_ref):
                return {
                    "action": "stay",
                    "chat": prev_chat,
                    "prev_chat": prev_chat,
                    "reason": "продолжение текущей темы",
                    "candidates": ranked[:5],
                }

        if not all_target_files and not q_tokens and not force:
            return {
                "action": "stay",
                "chat": prev_chat,
                "prev_chat": prev_chat,
                "reason": "короткое сообщение или приветствие",
                "candidates": ranked[:5],
            }

        others = [c for c in ranked if not c["active"]]
        best_other = others[0] if others else None

        # 1. Switch to a strongly matching existing chat (or empty chat when starting a new standalone task).
        if best_other is not None:
            strong_file_match = bool(best_other["file_hits"]) and not prev_chat["file_hits"]
            strong_topic_beat = (
                best_other["topic_score"] >= 3.2
                and best_other["topic_score"] >= prev_chat["topic_score"] + 2.2
            )
            if strong_file_match or strong_topic_beat or (force and best_other["score"] > prev_chat["score"]):
                switched = self.switch_chat(best_other["id"])
                reason = ", ".join(best_other["reasons"]) or "лучшее совпадение по истории"
                return {
                    "action": "switched",
                    "chat": switched,
                    "prev_chat": prev_chat,
                    "reason": reason,
                    "candidates": ranked[:5],
                }

        # 2. Isolate distinct new project/topic into a dedicated chat when enabled ('on').
        q_low = (query or "").strip().lower()
        follow_up_prefix = (
            "давай", "продолж", "теперь", "еще", "ещё", "исправ", "поправ", "добав", "измен",
            "провер", "запуст", "покаж", "почему", "ошибк", "не работа", "ok", "yes", "continue",
            "retry", "fix", "why", "так", "та ", "ок ", "окей", "хорошо", "верни", "сделай все",
        )
        has_continuation_cue = bool(
            _re.search(
                r"(допиш|додел|передел|исправ|поправ|продолж|контекст|контексут|промпт|прорм|"
                r"в\s+файл|этот\s+файл|этом\s+файл|рабоч(?:ем|ий|его)\s+стол|desktop|"
                r"не\s+напиши\s+а|а\s+допиш|а\s+исправ|ошибк|не\s+работа|"
                r"выше|просил|просид|предыдущ|то\s+что|все\s+что|всё\s+что|как\s+раньше|верни)",
                q_low,
            )
        )
        starts_follow_up = any(q_low.startswith(p) for p in follow_up_prefix) or has_continuation_cue
        document_task = bool(
            _re.search(
                r"(docx|докс|длакс|word|ворд|excel|эксель|xlsx|pdf|архив|zip|отч[её]т|документ|презентац|слайд)",
                q_low,
            )
        )
        looks_standalone = (
            document_task
            or len(q_files) >= 1
            or (
                len(q_tokens) >= 3
                and not starts_follow_up
                and bool(_re.search(r"\b(создай|сделай|напиши|разработай|новый|новую|новое|create|build|write|make)\b", q_low))
            )
            or (len(query.strip()) >= 55 and len(q_tokens) >= 4 and not starts_follow_up)
        )
        if document_task and not starts_follow_up:
            looks_standalone = True
        prev_has_other_topic = (
            (prev_chat["turns"] >= 2 or prev_chat["files"] >= 1)
            and not prev_chat["file_hits"]
            and len(prev_chat["token_hits"]) == 0
        )

        if (mode == "on" or force) and prev_has_other_topic and looks_standalone:
            title = self._suggest_chat_title(query, all_target_files)
            # Prefer reusing an existing clean empty chat before allocating a brand new one.
            empty_other = next((c for c in others if c["turns"] == 0 and c["files"] == 0 and self._is_generic_chat_title(c["title"])), None)
            if empty_other is not None:
                switched = self.switch_chat(empty_other["id"])
                if self._is_generic_chat_title(empty_other["title"]) and empty_other["title"].strip().lower() != "основной чат":
                    self.rename_chat(title)
                    switched = self.get_summary_stats()
                return {
                    "action": "switched",
                    "chat": switched,
                    "prev_chat": prev_chat,
                    "reason": "свободный пустой чат для новой темы",
                    "candidates": ranked[:5],
                }
            created = self.create_chat(title=title)
            return {
                "action": "created",
                "chat": created,
                "prev_chat": prev_chat,
                "reason": "новая отдельная тема (текущий чат сохранен чистым)",
                "candidates": ranked[:5],
            }

        if has_continuation_cue and not self.pinned_files:
            fallback_files = self.get_recent_pinned_files_across_chats()
            if fallback_files:
                self.pinned_files = list(fallback_files)
                self.save()

        return {
            "action": "stay",
            "chat": prev_chat,
            "prev_chat": prev_chat,
            "reason": ", ".join(prev_chat.get("reasons") or []) or "текущий чат подходит",
            "candidates": ranked[:5],
        }

    def get_summary_stats(self) -> dict[str, Any]:
        self._load()
        chats = self.list_chats()
        chat_num = next((c["num"] for c in chats if c["id"] == self.active_chat_id), 1)
        return {
            "id": self.active_chat_id,
            "num": chat_num,
            "title": self.active_chat_title,
            "chat_id": self.active_chat_id,
            "chat_num": chat_num,
            "chat_title": self.active_chat_title,
            "chats_count": len(chats),
            "auto_chat": self.get_auto_chat_mode(),
            "turns": len(self.conversation_turns),
            "pinned_files": self.pinned_files,
            "facts": len(self.facts),
            "context_md": str(self.md_path),
            "recent_turns": self.conversation_turns[-5:],
        }
