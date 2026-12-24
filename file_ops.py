from dataclasses import dataclass
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
import shutil
from typing import Dict, List, Optional, Tuple

try:
    from send2trash import send2trash
except ImportError:  # pragma: no cover
    send2trash = None  # type: ignore[assignment]


SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "AppData",
    "$RECYCLE.BIN",
    "System Volume Information",
}

PROTECTED_ROOT_NAMES = (
    r"c:\windows",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata",
)

# Common spoken aliases mapped to Windows known folder names under %USERPROFILE%
KNOWN_FOLDER_SUBPATHS: Dict[str, Tuple[str, ...]] = {
    "desktop": ("Desktop", r"OneDrive\Desktop"),
    "downloads": ("Downloads", r"OneDrive\Downloads"),
    "download": ("Downloads", r"OneDrive\Downloads"),
    "documents": ("Documents", r"OneDrive\Documents"),
    "document": ("Documents", r"OneDrive\Documents"),
    "docs": ("Documents", r"OneDrive\Documents"),
    "pictures": ("Pictures", r"OneDrive\Pictures"),
    "picture": ("Pictures", r"OneDrive\Pictures"),
    "photos": ("Pictures", r"OneDrive\Pictures"),
    "screenshots": (r"Pictures\Screenshots", r"OneDrive\Pictures\Screenshots"),
    "screenshot": (r"Pictures\Screenshots", r"OneDrive\Pictures\Screenshots"),
    "videos": ("Videos", r"OneDrive\Videos"),
    "video": ("Videos", r"OneDrive\Videos"),
    "music": ("Music", r"OneDrive\Music"),
    "home": ("",),
    "user": ("",),
}


@dataclass
class UndoEntry:
    op: str  # "rename" | "move" | "copy" | "mkdir"
    src: Path
    dst: Path


def _norm(text: str) -> str:
    """Normalize names for fuzzy voice matching (ignore case, punctuation, spacing)."""
    cleaned = re.sub(r"[_\-.,()\[\]{}'\"]+", " ", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_protected(path: Path) -> bool:
    try:
        resolved = str(path.resolve()).lower().rstrip("\\")
    except OSError:
        resolved = str(path).lower().rstrip("\\")
    for root in PROTECTED_ROOT_NAMES:
        if resolved == root or resolved.startswith(root + "\\"):
            return True
    if len(resolved) <= 3 and resolved.endswith(":"):
        return True
    return False


def get_home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def resolve_known_folder(name: str) -> Optional[Path]:
    """Resolve spoken aliases like 'desktop', 'downloads', 'screenshots', or an absolute path."""
    raw = name.strip().strip('"').strip("'")
    if not raw:
        return None
    low = _norm(raw)
    low = re.sub(r"^(?:the|my|a)\s+", "", low)
    low = re.sub(r"\s+(?:folder|directory|dir)$", "", low).strip()

    # Direct drive/path support (e.g. "C:\temp")
    if re.match(r"^[a-z]:[\\/]", raw, flags=re.IGNORECASE):
        p = Path(raw)
        if p.exists() and p.is_dir():
            return p

    home = get_home_dir()
    subpaths = KNOWN_FOLDER_SUBPATHS.get(low)
    if subpaths:
        for rel in subpaths:
            candidate = home / rel if rel else home
            if candidate.exists() and candidate.is_dir():
                return candidate
        # Fallback to first subpath even if OneDrive is preferred
        fallback = home / subpaths[0] if subpaths[0] else home
        return fallback
    return None


def get_search_roots() -> List[Path]:
    """Return existing user roots ordered from most-common to least-common."""
    ordered_aliases = ("desktop", "downloads", "documents", "pictures", "videos", "music")
    seen: set[str] = set()
    roots: List[Path] = []
    for alias in ordered_aliases:
        p = resolve_known_folder(alias)
        if p is not None and p.exists() and p.is_dir():
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                roots.append(p)
    # Also include the workspace parent's Desktop items already covered, plus home top-level
    return roots


def _deduplicate_dest(dest: Path) -> Path:
    """Return a non-colliding path like 'file (1).pdf' if dest already exists."""
    if not dest.exists():
        return dest
    stem = dest.stem if dest.is_file() or dest.suffix else dest.name
    suffix = dest.suffix if (dest.is_file() or dest.suffix) else ""
    parent = dest.parent
    for idx in range(1, 1000):
        candidate = parent / f"{stem} ({idx}){suffix}"
        if not candidate.exists():
            return candidate
    return dest


def _score_match(query: str, candidate: Path) -> float:
    """Score how well a spoken query matches a file or folder path (0.0..1.0+)."""
    q_norm = _norm(query)
    q_comp = _compact(query)
    if not q_norm or not q_comp:
        return 0.0

    name_norm = _norm(candidate.name)
    name_comp = _compact(candidate.name)
    stem_norm = _norm(candidate.stem) if candidate.is_file() else name_norm
    stem_comp = _compact(candidate.stem) if candidate.is_file() else name_comp

    # Exact match on full name or stem (extension-less voice reference)
    if q_norm == name_norm or q_norm == stem_norm:
        return 1.0
    if q_comp == name_comp or q_comp == stem_comp:
        return 0.97

    # Whole-token or substring match
    q_tokens = q_norm.split()
    stem_tokens = set(stem_norm.split())
    if q_tokens and all(tok in stem_tokens for tok in q_tokens):
        return 0.90 - min(0.10, 0.01 * max(0, len(stem_tokens) - len(q_tokens)))
    if q_comp in stem_comp or q_comp in name_comp:
        ratio = len(q_comp) / max(len(stem_comp), 1)
        return 0.72 + 0.16 * min(1.0, ratio)

    # Fuzzy similarity fallback (handles STT misspellings like "hal ticket")
    s1 = SequenceMatcher(None, q_norm, stem_norm).ratio()
    s2 = SequenceMatcher(None, q_comp, stem_comp).ratio()
    return max(s1, s2) * 0.85


class FileManager:
    """Safe user-folder search and file/folder operations for voice commands."""

    def __init__(self, max_depth: int = 3) -> None:
        self.max_depth = max_depth
        self._undo_stack: List[UndoEntry] = []

    @staticmethod
    def _clean_item_query(name: str) -> str:
        s = name.strip().strip('"').strip("'")
        s = re.sub(r"^(?:the|my|a|an)\s+", "", s, flags=re.IGNORECASE)
        s = re.sub(r"^(?:file|folder|directory|document|image|photo|pdf)\s+(?:named|called)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"^(?:named|called)\s+", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s+(?:file|folder|directory)$", "", s, flags=re.IGNORECASE)
        return s.strip()

    @staticmethod
    def _clean_folder_query(name: str) -> str:
        s = name.strip().strip('"').strip("'")
        s = re.sub(r"^(?:the|my|a|an)\s+", "", s, flags=re.IGNORECASE)
        s = re.sub(r"^(?:folder|directory)\s+(?:named|called)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s+(?:folder|directory|dir)$", "", s, flags=re.IGNORECASE)
        return s.strip()

    def _iter_candidates(self, root: Path, kind: str = "any", max_depth: Optional[int] = None):
        limit = self.max_depth if max_depth is None else max_depth
        root_depth = len(root.parts)
        for cur_root, dirnames, filenames in os.walk(root):
            cur_path = Path(cur_root)
            depth = len(cur_path.parts) - root_depth
            # Prune skipped/hidden/system directories in-place
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIR_NAMES and not d.startswith(".")
            ]
            if depth >= limit:
                dirnames[:] = []

            if kind in ("any", "folder"):
                for d in dirnames:
                    yield cur_path / d, depth
            if kind in ("any", "file"):
                for f in filenames:
                    if not f.startswith("~$"):  # ignore Office lock files
                        yield cur_path / f, depth

    def find_item(
        self,
        query: str,
        source_folder: str = "",
        kind: str = "any",
        min_score: float = 0.62,
    ) -> Optional[Path]:
        """Find best matching file or folder inside source_folder or common user roots."""
        clean_q = self._clean_item_query(query)
        if not clean_q:
            return None

        # If caller explicitly asked for a known folder as a folder query
        if kind == "folder" and not source_folder:
            known = resolve_known_folder(clean_q)
            if known is not None and known.exists():
                return known

        roots: List[Path] = []
        if source_folder:
            src_path = self.resolve_folder(source_folder)
            if src_path is not None and src_path.exists():
                roots = [src_path]
            else:
                return None
        else:
            roots = get_search_roots()

        best_path: Optional[Path] = None
        best_rank = (-1.0, 0)  # (score, -depth)
        for root_idx, root in enumerate(roots):
            for candidate, depth in self._iter_candidates(root, kind=kind):
                score = _score_match(clean_q, candidate)
                if score < min_score:
                    continue
                # Slightly favor shallower items and earlier roots (Desktop -> Downloads -> Documents)
                adjusted = score - (0.015 * depth) - (0.004 * root_idx)
                rank = (adjusted, -depth)
                if rank > best_rank:
                    best_rank = rank
                    best_path = candidate
                    if score >= 0.99 and depth == 0 and root_idx == 0:
                        return best_path
        return best_path

    def resolve_folder(self, folder_query: str) -> Optional[Path]:
        """Resolve a spoken folder name to a directory Path."""
        clean = self._clean_folder_query(folder_query)
        if not clean:
            return None
        known = resolve_known_folder(clean)
        if known is not None and known.exists() and known.is_dir():
            return known
        return self.find_item(clean, kind="folder", min_score=0.65)

    def open_folder(self, folder_query: str) -> Tuple[bool, Optional[Path], str]:
        folder = self.resolve_folder(folder_query)
        if folder is None or not folder.exists():
            return False, None, f"I could not find a folder named {folder_query}."
        os.startfile(str(folder))
        return True, folder, f"Opening folder {folder.name}."

    def open_file(self, file_query: str, source_folder: str = "") -> Tuple[bool, Optional[Path], str]:
        item = self.find_item(file_query, source_folder=source_folder, kind="file")
        if item is None:
            # Fallback: maybe user said "open X" referring to a folder
            item = self.find_item(file_query, source_folder=source_folder, kind="folder")
        if item is None or not item.exists():
            where = f" in {source_folder}" if source_folder else ""
            return False, None, f"I could not find {file_query}{where}."
        os.startfile(str(item))
        return True, item, f"Opening {item.name}."

    def rename_item(
        self,
        old_name: str,
        new_name: str,
        source_folder: str = "",
        kind: str = "any",
    ) -> Tuple[bool, str]:
        target = self.find_item(old_name, source_folder=source_folder, kind=kind)
        if target is None or not target.exists():
            where = f" in {source_folder}" if source_folder else ""
            return False, f"I could not find {old_name}{where}."
        if _is_protected(target):
            return False, "I cannot rename system files or folders."

        clean_new = self._clean_item_query(new_name)
        clean_new = re.sub(r'[<>:"/\\|?*]+', "", clean_new).strip().rstrip(".")
        if not clean_new:
            return False, "The new name is not valid."

        # Preserve original extension when renaming a file without specifying one
        if target.is_file() and target.suffix and not Path(clean_new).suffix:
            clean_new = clean_new + target.suffix

        dest = target.parent / clean_new
        if dest.exists() and dest.resolve() != target.resolve():
            return False, f"{clean_new} already exists in {target.parent.name}."

        old_label = target.name
        target.rename(dest)
        self._undo_stack.append(UndoEntry(op="rename", src=target, dst=dest))
        return True, f"Renamed {old_label} to {dest.name}."

    def delete_item(self, path: Path) -> Tuple[bool, str]:
        """Safely move a file or folder to the Windows Recycle Bin."""
        if not path.exists():
            return False, f"{path.name} no longer exists."
        if _is_protected(path):
            return False, "I refuse to delete system files or folders."
        if send2trash is None:
            return False, "send2trash is not installed, so I stopped to protect your files."
        send2trash(str(path))
        return True, f"Moved {path.name} to the Recycle Bin."

    def copy_or_move(
        self,
        op: str,
        src: Path,
        dest_folder_query: str,
    ) -> Tuple[bool, Optional[Path], str]:
        """Copy or move src into dest_folder_query safely."""
        if not src.exists():
            return False, None, f"{src.name} no longer exists."
        if op == "cut" and _is_protected(src):
            return False, None, "I cannot move system files or folders."

        dest_dir = self.resolve_folder(dest_folder_query)
        if dest_dir is None or not dest_dir.exists() or not dest_dir.is_dir():
            return False, None, f"I could not find destination folder {dest_folder_query}."
        if _is_protected(dest_dir):
            return False, None, "I cannot paste into a protected system folder."

        dest_path = dest_dir / src.name
        if src.is_dir():
            try:
                if dest_dir.resolve().is_relative_to(src.resolve()):
                    return False, None, "Cannot copy or move a folder into itself."
            except ValueError:
                pass

        if dest_path.exists():
            if dest_path.resolve() == src.resolve():
                if op == "cut":
                    return True, dest_path, f"{src.name} is already in {dest_dir.name}."
                dest_path = _deduplicate_dest(dest_path)
            else:
                dest_path = _deduplicate_dest(dest_path)

        if op == "copy":
            if src.is_dir():
                shutil.copytree(src, dest_path)
            else:
                shutil.copy2(src, dest_path)
            self._undo_stack.append(UndoEntry(op="copy", src=src, dst=dest_path))
            return True, dest_path, f"Copied {src.name} to {dest_dir.name}."

        # cut / move
        shutil.move(str(src), str(dest_path))
        self._undo_stack.append(UndoEntry(op="move", src=src, dst=dest_path))
        return True, dest_path, f"Moved {src.name} to {dest_dir.name}."

    def create_folder(self, folder_name: str, parent_folder: str = "desktop") -> Tuple[bool, Optional[Path], str]:
        parent = self.resolve_folder(parent_folder or "desktop")
        if parent is None or not parent.exists():
            return False, None, f"I could not find folder {parent_folder}."
        if _is_protected(parent):
            return False, None, "I cannot create folders in a system directory."
        clean = self._clean_folder_query(folder_name)
        clean = re.sub(r'[<>:"/\\|?*]+', "", clean).strip().rstrip(".")
        if not clean:
            return False, None, "That folder name is not valid."
        target = parent / clean
        if target.exists():
            return False, target, f"Folder {clean} already exists in {parent.name}."
        target.mkdir(parents=False, exist_ok=False)
        self._undo_stack.append(UndoEntry(op="mkdir", src=target, dst=target))
        return True, target, f"Created folder {clean} in {parent.name}."

    def undo_last(self) -> Tuple[bool, str]:
        if not self._undo_stack:
            return False, "Nothing to undo."
        entry = self._undo_stack.pop()
        if entry.op == "rename":
            if entry.dst.exists() and not entry.src.exists():
                entry.dst.rename(entry.src)
                return True, f"Undid rename back to {entry.src.name}."
            return False, "Could not undo rename because the file changed."
        if entry.op == "move":
            if entry.dst.exists() and not entry.src.exists():
                shutil.move(str(entry.dst), str(entry.src))
                return True, f"Moved {entry.dst.name} back to {entry.src.parent.name}."
            return False, "Could not undo move because the destination changed."
        if entry.op == "copy":
            if entry.dst.exists() and send2trash is not None:
                send2trash(str(entry.dst))
                return True, f"Removed copied {entry.dst.name} to Recycle Bin."
            return False, "Could not undo copy."
        if entry.op == "mkdir":
            if entry.dst.exists() and send2trash is not None:
                send2trash(str(entry.dst))
                return True, f"Moved folder {entry.dst.name} to Recycle Bin."
            return False, "Could not undo folder creation."
        return False, "Nothing to undo."
