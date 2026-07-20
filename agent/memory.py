"""
对话记忆管理 v2

- 短期对话窗口（最近 20 轮）
- 定期摘要（每 2 小时压缩旧对话）
- 与 RAG 经验库独立（经验库在 core/rag.py）
"""

from typing import List, Optional, Callable


class ConversationMemory:
    """对话记忆管理器"""

    MAX_SHORT_TERM = 20       # 短期窗口最多保留 40 条消息（20 轮）
    MAX_LONG_TERM = 100       # 长期摘要最多保留 100 条
    SUMMARY_THRESHOLD = 30    # 短期消息超过 30 条触发摘要

    def __init__(self):
        self.short_term: List[dict] = []      # [{"role":"user","content":"..."}, ...]
        self.long_summaries: List[str] = []    # 已压缩的对话摘要

    def add(self, role: str, content: str):
        self.short_term.append({"role": role, "content": content})

    def needs_summary(self) -> bool:
        return len(self.short_term) >= self.SUMMARY_THRESHOLD

    def summarize_range(self, summarizer: Callable):
        """
        将前 20 条短期消息压缩为一个摘要，追加到长期记忆
        summarizer: 接受 messages 列表，返回摘要字符串
        """
        if len(self.short_term) < self.SUMMARY_THRESHOLD:
            return

        old = self.short_term[: self.MAX_SHORT_TERM]
        self.short_term = self.short_term[self.MAX_SHORT_TERM:]

        messages = [{"role": "system", "content": "你是一个摘要助手。用一句话概括以下对话。"}]
        messages.extend(old)

        try:
            summary = summarizer(messages)
        except Exception:
            summary = f"[对话摘要] {len(old)} 条消息"

        self.long_summaries.append(summary)

        # 限制长期摘要数量
        if len(self.long_summaries) > self.MAX_LONG_TERM:
            self.long_summaries = self.long_summaries[-self.MAX_LONG_TERM:]

    def get_context(self, max_short: int = 20) -> List[dict]:
        """返回当前对话上下文（最近的消息），用于注入 LLM"""
        return self.short_term[-max_short * 2:] if self.short_term else []

    def get_full_context(self) -> str:
        """返回包含摘要的完整上下文，用于盘后复盘等"""
        parts = []
        if self.long_summaries:
            parts.append("## 历史摘要\n" + "\n".join(self.long_summaries[-5:]))
        if self.short_term:
            parts.append(
                "## 近期对话\n"
                + "\n".join(
                    f"{m['role']}: {m['content'][:200]}" for m in self.short_term[-10:]
                )
            )
        return "\n".join(parts)

    def clear(self):
        self.short_term.clear()
