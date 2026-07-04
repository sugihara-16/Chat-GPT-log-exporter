#!/usr/bin/env python3
"""Export a public ChatGPT share link to a Markdown log.

The current ChatGPT share page embeds the conversation as a React Router
stream. This script decodes that stream directly, which preserves Markdown,
math notation, pseudo-code, code blocks, tool outputs, and attachment metadata
better than scraping rendered text from the DOM.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


@dataclass
class ExportResult:
    output_path: Path
    title: str
    conversation_id: str | None
    message_count: int
    skipped_count: int


class ChatGPTShareError(RuntimeError):
    """Raised when the share page cannot be decoded."""


def fetch_html(url: str, timeout: int) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(charset, errors="replace")
    except urllib.error.URLError as exc:
        raise ChatGPTShareError(f"Failed to fetch URL: {exc}") from exc


def extract_enqueue_chunks(page_html: str) -> list[str]:
    chunks: list[str] = []
    decoder = json.JSONDecoder()
    needle = "streamController.enqueue("
    pos = 0

    while True:
        start = page_html.find(needle, pos)
        if start == -1:
            break
        arg_start = start + len(needle)
        try:
            value, end = decoder.raw_decode(page_html[arg_start:])
        except json.JSONDecodeError:
            pos = arg_start
            continue
        if isinstance(value, str):
            chunks.append(value)
        pos = arg_start + end

    return chunks


def decode_react_router_table(table: list[Any]) -> Any:
    """Decode the reference-table format used in ChatGPT share pages."""

    memo: dict[int, Any] = {}

    def decode_ref(index: int) -> Any:
        if index < 0:
            return None
        if index in memo:
            return memo[index]
        try:
            value = table[index]
        except IndexError as exc:
            raise ChatGPTShareError(f"Invalid React Router reference: {index}") from exc

        if isinstance(value, dict):
            decoded: dict[Any, Any] = {}
            memo[index] = decoded
            for raw_key, raw_value in value.items():
                key = decode_key(raw_key)
                decoded[key] = decode_ref(raw_value) if isinstance(raw_value, int) else decode_value(raw_value)
            return decoded

        if isinstance(value, list):
            decoded_list: list[Any] = []
            memo[index] = decoded_list
            decoded_list.extend(
                decode_ref(item) if isinstance(item, int) else decode_value(item)
                for item in value
            )
            return decoded_list

        memo[index] = value
        return value

    def decode_key(raw_key: Any) -> Any:
        if isinstance(raw_key, str) and re.fullmatch(r"_\d+", raw_key):
            return decode_ref(int(raw_key[1:]))
        return raw_key

    def decode_value(value: Any) -> Any:
        if isinstance(value, dict):
            return {decode_key(key): decode_ref(val) if isinstance(val, int) else decode_value(val) for key, val in value.items()}
        if isinstance(value, list):
            return [decode_ref(item) if isinstance(item, int) else decode_value(item) for item in value]
        return value

    return decode_ref(0)


def extract_root_data(page_html: str) -> Any:
    for chunk in extract_enqueue_chunks(page_html):
        stripped = chunk.strip()
        if not stripped.startswith("["):
            continue
        try:
            table = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(table, list):
            root = decode_react_router_table(table)
            if find_conversation_data(root) is not None:
                return root

    next_data = extract_next_data(page_html)
    if next_data is not None:
        return next_data

    raise ChatGPTShareError("Could not find conversation data in this share page.")


def extract_next_data(page_html: str) -> Any | None:
    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return None
    raw_json = html_lib.unescape(match.group(1))
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError:
        return None


def find_conversation_data(root: Any) -> dict[str, Any] | None:
    stack = [root]
    seen: set[int] = set()

    while stack:
        item = stack.pop()
        item_id = id(item)
        if item_id in seen:
            continue
        seen.add(item_id)

        if isinstance(item, dict):
            if (
                ("linear_conversation" in item or "mapping" in item)
                and ("conversation_id" in item or "current_node" in item or "title" in item)
            ):
                return item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)

    return None


def ordered_nodes(data: dict[str, Any]) -> list[dict[str, Any]]:
    linear = data.get("linear_conversation")
    if isinstance(linear, list):
        return [node for node in linear if isinstance(node, dict)]

    mapping = data.get("mapping")
    current_node = data.get("current_node")
    if not isinstance(mapping, dict) or not current_node:
        return []

    nodes: list[dict[str, Any]] = []
    visited: set[str] = set()
    node_id = str(current_node)
    while node_id and node_id not in visited:
        visited.add(node_id)
        node = mapping.get(node_id)
        if not isinstance(node, dict):
            break
        nodes.append(node)
        parent = node.get("parent")
        node_id = str(parent) if parent else ""

    nodes.reverse()
    return nodes


def format_timestamp(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def max_backtick_run(text: str) -> int:
    runs = re.findall(r"`+", text)
    return max((len(run) for run in runs), default=0)


def fenced_block(text: str, language: str = "") -> str:
    fence = "`" * max(3, max_backtick_run(text) + 1)
    language = re.sub(r"[^A-Za-z0-9_+.#-]", "", language or "")
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def json_block(value: Any) -> str:
    return fenced_block(json.dumps(value, ensure_ascii=False, indent=2), "json")


def render_text_parts(parts: Any) -> str:
    if not isinstance(parts, list):
        return ""

    rendered: list[str] = []
    for part in parts:
        if isinstance(part, str):
            rendered.append(part)
        elif isinstance(part, dict):
            rendered.append(render_structured_part(part))
        elif part is not None:
            rendered.append(str(part))

    return "\n\n".join(item.rstrip() for item in rendered if item is not None).strip()


def render_structured_part(part: dict[str, Any]) -> str:
    part_type = part.get("content_type") or part.get("type")
    if part_type in {"text", "input_text"} and isinstance(part.get("text"), str):
        return part["text"]
    if part_type in {"image", "image_asset_pointer", "input_image"}:
        label = part.get("name") or part.get("alt_text") or "image"
        pointer = part.get("asset_pointer") or part.get("url") or part.get("image_url")
        return f"![{label}]({pointer})" if pointer else f"![{label}]()"
    return json_block(part)


def render_thoughts(content: dict[str, Any]) -> str:
    thoughts = content.get("thoughts")
    if not isinstance(thoughts, list):
        return json_block(content)

    sections: list[str] = []
    for index, thought in enumerate(thoughts, start=1):
        if not isinstance(thought, dict):
            sections.append(str(thought))
            continue
        lines = [f"### Thought {index}"]
        summary = thought.get("summary")
        body = thought.get("content")
        chunks = thought.get("chunks")
        if summary:
            lines.append(f"**Summary:** {summary}")
        if body:
            lines.append(str(body).strip())
        elif isinstance(chunks, list) and chunks:
            lines.extend(str(chunk).strip() for chunk in chunks if chunk)
        sections.append("\n\n".join(lines).strip())
    return "\n\n".join(sections).strip()


def render_content(content: dict[str, Any]) -> str:
    content_type = content.get("content_type")

    if content_type in {"text", "multimodal_text"}:
        return render_text_parts(content.get("parts"))
    if content_type == "code":
        return fenced_block(str(content.get("text", "")), str(content.get("language") or ""))
    if content_type == "execution_output":
        return fenced_block(str(content.get("text", "")), "text")
    if content_type == "thoughts":
        return render_thoughts(content)
    if content_type == "reasoning_recap":
        return str(content.get("content", "")).strip()
    if content_type == "model_editable_context":
        value = content.get("model_set_context", "")
        return fenced_block(str(value), "text") if value else ""
    if not content:
        return ""
    return json_block(content)


def render_attachments(message: dict[str, Any]) -> str:
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    attachments = metadata.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        return ""

    lines = ["**Attachments**", ""]
    for attachment in attachments:
        if not isinstance(attachment, dict):
            lines.append(f"- {attachment}")
            continue
        name = attachment.get("name") or attachment.get("id") or "attachment"
        details = []
        if attachment.get("mimeType"):
            details.append(str(attachment["mimeType"]))
        if attachment.get("id"):
            details.append(str(attachment["id"]))
        suffix = f" ({'; '.join(details)})" if details else ""
        lines.append(f"- {name}{suffix}")
    return "\n".join(lines).strip()


def has_renderable_message(message: dict[str, Any]) -> bool:
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    return bool(render_content(content).strip() or render_attachments(message).strip())


def should_include_message(message: dict[str, Any], scope: str) -> bool:
    if not has_renderable_message(message):
        return False

    role = ((message.get("author") or {}).get("role") or "").lower()
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    hidden = bool(metadata.get("is_visually_hidden_from_conversation"))
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    content_type = content.get("content_type")

    if scope == "complete":
        return True
    if scope == "visible":
        return role in {"user", "assistant"} and not hidden and content_type in {"text", "multimodal_text"}
    raise ValueError(f"Unknown scope: {scope}")


def role_label(message: dict[str, Any]) -> str:
    role = ((message.get("author") or {}).get("role") or "message").lower()
    labels = {
        "assistant": "Assistant",
        "user": "User",
        "system": "System",
        "tool": "Tool",
    }
    return labels.get(role, role.title())


def render_message(node: dict[str, Any], message: dict[str, Any], index: int) -> str:
    content = message.get("content") if isinstance(message.get("content"), dict) else {}
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    content_type = content.get("content_type") or "unknown"
    flags = []
    if metadata.get("is_visually_hidden_from_conversation"):
        flags.append("hidden")
    if content_type != "text":
        flags.append(str(content_type))

    heading = f"## {index:04d} {role_label(message)}"
    if flags:
        heading += f" [{', '.join(flags)}]"

    meta_items = []
    for key, value in (
        ("id", message.get("id") or node.get("id")),
        ("parent", node.get("parent")),
        ("status", message.get("status")),
        ("recipient", message.get("recipient")),
        ("created", format_timestamp(message.get("create_time"))),
        ("updated", format_timestamp(message.get("update_time"))),
    ):
        if value:
            meta_items.append(f"{key}: {value}")

    body_parts = []
    rendered_content = render_content(content).strip()
    if rendered_content:
        body_parts.append(rendered_content)

    attachments = render_attachments(message).strip()
    if attachments:
        body_parts.append(attachments)

    meta_comment = f"<!-- {' | '.join(meta_items)} -->" if meta_items else ""
    body = "\n\n".join(body_parts).strip()
    return "\n\n".join(part for part in [heading, meta_comment, body] if part).rstrip()


def sanitize_filename(value: str, fallback: str = "chatgpt_log") -> str:
    value = value.strip()
    value = re.sub(r"[\\/:*?\"<>|]+", "_", value)
    value = re.sub(r"\s+", "_", value)
    value = value.strip("._")
    if not value:
        value = fallback
    return value[:120]


def share_id_from_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if "share" in parts:
        index = parts.index("share")
        if index + 1 < len(parts):
            return parts[index + 1]
    return parts[-1] if parts else None


def default_output_path(out_dir: Path, title: str, url: str) -> Path:
    share_id = share_id_from_url(url)
    slug = sanitize_filename(title)
    if share_id:
        filename = f"{slug}_{share_id[:8]}.md"
    else:
        filename = f"{slug}.md"
    return out_dir / filename


def markdown_header(data: dict[str, Any], url: str, scope: str, included: int, skipped: int) -> str:
    title = str(data.get("title") or data.get("conversation_id") or "ChatGPT Conversation")
    created = format_timestamp(data.get("create_time"))
    updated = format_timestamp(data.get("update_time"))
    extracted = datetime.now(timezone.utc).isoformat()

    lines = [
        f"# ChatGPT Log: {title}",
        "",
        f"- Source: <{url}>",
        f"- Scope: `{scope}`",
        f"- Extracted: {extracted}",
    ]
    if data.get("conversation_id"):
        lines.append(f"- Conversation ID: `{data['conversation_id']}`")
    if data.get("default_model_slug"):
        lines.append(f"- Default model: `{data['default_model_slug']}`")
    if created:
        lines.append(f"- Created: {created}")
    if updated:
        lines.append(f"- Updated: {updated}")
    lines.append(f"- Messages exported: {included}")
    lines.append(f"- Nodes skipped: {skipped}")
    return "\n".join(lines).rstrip()


def export_markdown(url: str, output: Path | None, out_dir: Path, timeout: int, scope: str, save_json: bool) -> ExportResult:
    page_html = fetch_html(url, timeout=timeout)
    root = extract_root_data(page_html)
    data = find_conversation_data(root)
    if data is None:
        raise ChatGPTShareError("Decoded page data did not contain a conversation.")

    title = str(data.get("title") or "ChatGPT Conversation")
    nodes = ordered_nodes(data)
    rendered_messages: list[str] = []
    skipped_count = 0

    for node in nodes:
        message = node.get("message")
        if not isinstance(message, dict):
            skipped_count += 1
            continue
        if not should_include_message(message, scope):
            skipped_count += 1
            continue
        rendered_messages.append(render_message(node, message, len(rendered_messages) + 1))

    if output is None:
        out_dir.mkdir(parents=True, exist_ok=True)
        output = default_output_path(out_dir, title, url)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)

    markdown = markdown_header(data, url, scope, len(rendered_messages), skipped_count)
    if rendered_messages:
        markdown += "\n\n" + "\n\n---\n\n".join(rendered_messages)
    markdown += "\n"

    output.write_text(markdown, encoding="utf-8")

    if save_json:
        json_path = output.with_suffix(".json")
        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    return ExportResult(
        output_path=output,
        title=title,
        conversation_id=str(data.get("conversation_id")) if data.get("conversation_id") else None,
        message_count=len(rendered_messages),
        skipped_count=skipped_count,
    )


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export a public ChatGPT share URL to a Markdown log.",
    )
    parser.add_argument("url", help="ChatGPT share URL, e.g. https://chatgpt.com/share/...")
    parser.add_argument("-o", "--output", type=Path, help="Markdown output path.")
    parser.add_argument("--out-dir", type=Path, default=Path("chatgpt_logs"), help="Output directory when --output is omitted.")
    parser.add_argument("--timeout", type=int, default=30, help="HTTP timeout in seconds.")
    parser.add_argument(
        "--scope",
        choices=("complete", "visible"),
        default="complete",
        help="complete exports every renderable node; visible exports only visible user/assistant text messages.",
    )
    parser.add_argument("--save-json", action="store_true", help="Also save the decoded conversation data as JSON.")
    return parser.parse_args(list(argv))


def main(argv: Iterable[str] = sys.argv[1:]) -> int:
    args = parse_args(argv)
    try:
        result = export_markdown(
            url=args.url,
            output=args.output,
            out_dir=args.out_dir,
            timeout=args.timeout,
            scope=args.scope,
            save_json=args.save_json,
        )
    except ChatGPTShareError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote: {result.output_path}")
    print(f"Title: {result.title}")
    if result.conversation_id:
        print(f"Conversation ID: {result.conversation_id}")
    print(f"Messages exported: {result.message_count}")
    print(f"Nodes skipped: {result.skipped_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
