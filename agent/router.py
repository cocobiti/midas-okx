"""
Agent 路由层 v2

改进：
1. OpenAI function calling 替代正则解析
2. Telegram 会话与工具调用固定使用 MiMo
3. Agent 自检（状态查询）
4. 更健壮的错误处理
"""

import json
import logging
import time
from typing import Optional

from agent.llm import llm
from agent.memory import ConversationMemory
from agent.soul import AGENT_SOUL, AGENT_SHORT
from agent.tools import TOOL_DEFINITIONS, tools
from core.account import get_account_metrics


logger = logging.getLogger(__name__)


# 将工具定义转为 OpenAI function calling 格式
def _to_openai_tools() -> list[dict]:
    openai_tools = []
    for tool in TOOL_DEFINITIONS:
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": {
                    "type": "object",
                    "properties": tool.get("parameters", {}),
                    "required": tool.get("required", []),
                    "additionalProperties": False,
                },
            },
        })
    return openai_tools


class AgentRouter:
    """Agent 路由核心 v2"""

    def __init__(self):
        self.memory = ConversationMemory()
        self.experience = None
        self.scheduler = None          # apscheduler（外部注入）
        self._start_time = time.time()
        self._pending_tool_calls = None
        self._pending_tool_deadline = 0.0

    MUTATING_TOOLS = {
        "start_trading", "stop_trading", "trade", "exit_trade",
        "pause_job", "resume_job", "remove_job", "add_symbol",
        "remove_symbol", "set_risk_params",
    }

    def process(self, user_message: str) -> str:
        """
        处理一条用户消息
        走 function calling 流程，最多两轮
        """
        normalized = user_message.strip()
        if normalized == "确认执行":
            if self._pending_tool_calls and time.time() <= self._pending_tool_deadline:
                pending = self._pending_tool_calls
                self._pending_tool_calls = None
                self._pending_tool_deadline = 0.0
                results = self._execute_tools(pending)
                return "已执行：\n" + "\n".join(item["content"] for item in results)
            return "没有待确认操作，或确认已过期。"
        if normalized in {"取消执行", "取消"} and self._pending_tool_calls:
            self._pending_tool_calls = None
            self._pending_tool_deadline = 0.0
            return "已取消待执行操作。"

        # 快速路径
        fast_reply = self._keyword_route(user_message)
        if fast_reply:
            self._record("user", user_message)
            self._record("assistant", fast_reply)
            return fast_reply

        # 构建上下文
        context = self.memory.get_context() if self.memory else []
        system_prompt = self._build_system_prompt()

        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(context)
        messages.append({"role": "user", "content": user_message})

        openai_tools = _to_openai_tools()

        # 第一轮：看 LLM 要不要调工具
        first_resp = self._chat_with_fc(
            messages, openai_tools, model="mimo"
        )

        if first_resp.get("tool_calls"):
            mutating = [
                tc for tc in first_resp["tool_calls"]
                if tc["function"]["name"] in self.MUTATING_TOOLS
            ]
            if mutating:
                self._pending_tool_calls = mutating
                self._pending_tool_deadline = time.time() + 120
                actions = ", ".join(tc["function"]["name"] for tc in mutating)
                return f"高风险操作待确认：{actions}\n两分钟内回复“确认执行”；回复“取消执行”可取消。"
            # 执行工具调用
            tool_msgs = self._execute_tools(first_resp["tool_calls"])
            msg = {
                "role": "assistant",
                "content": first_resp.get("content") or "",
                "tool_calls": first_resp["tool_calls"],
            }
            if "reasoning_content" in first_resp:
                msg["reasoning_content"] = first_resp["reasoning_content"]
            messages.append(msg)
            messages.extend(tool_msgs)

            # 第二轮：分析工具结果
            final_resp = self._chat_with_fc(
                messages, tools=None, model="mimo"
            )
            reply = final_resp.get("content", str(final_resp))
            if not reply or "<tool_call>" in reply:
                logger.warning("模型未正确总结工具结果，直接返回工具输出")
                reply = "\n".join(item["content"] for item in tool_msgs)
        else:
            reply = first_resp.get("content", "嗯，我在听。")

        self._record("user", user_message)
        self._record("assistant", reply)
        return reply

    def _chat_with_fc(
        self,
        messages: list,
        tools: Optional[list] = None,
        model: str = "mimo",
    ) -> dict:
        """
        调用 LLM，支持 function calling。
        Telegram 会话固定使用指定的 MiMo 模型。
        """
        # 选择正确的 client
        if model == "mimo":
            client = llm.mimo
            model_name = llm.mimo_model
        elif model == "deepseek":
            client = llm.deepseek
            model_name = llm.ds_model
        else:
            client = llm.gemini
            model_name = llm.gemini_model

        kwargs = {
            "model": model_name,
            "messages": messages,
            "temperature": 0.7 if model == "mimo" else 0.3,
            "max_tokens": 1024,
            "timeout": 15.0,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        try:
            resp = client.chat.completions.create(**kwargs)
            choice = resp.choices[0]

            result = {"content": choice.message.content or ""}
            
            if hasattr(choice.message, "reasoning_content") and choice.message.reasoning_content:
                result["reasoning_content"] = choice.message.reasoning_content

            if choice.message.tool_calls:
                result["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in choice.message.tool_calls
                ]

            return result
        except Exception as e:
            logger.warning("%s 模型调用失败: %s", model, e)
            return {"content": f"模型暂时不可用，稍后再试。"}

    def _execute_tools(self, tool_calls: list) -> list[dict]:
        """执行工具调用，返回 tool role 消息列表"""
        tool_msgs = []
        for tc in tool_calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError:
                args = {}

            result = tools.execute(name, args)
            tool_msgs.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })
        return tool_msgs

    def _keyword_route(self, msg: str) -> Optional[str]:
        msg_lower = msg.lower().strip()
        if msg_lower in ("hi", "hello", "你好", "在吗", "hi midas"):
            return "我在，cc。有什么事？"
        if msg_lower in ("谢谢", "thanks", "thx"):
            return "客气。"
        if msg_lower in ("状态", "还活着吗", "运行正常吗", "running"):
            return self._status_report()
        return None

    def _build_system_prompt(self) -> str:
        """构建 system prompt"""
        prompt = (
            AGENT_SOUL
            + f"\n\n当前运行时长: {int((time.time() - self._start_time) / 3600)} 小时"
        )
        prompt += "\n\n## 当前权威运行状态\n" + tools.tool_get_market_status({})
        if tools.config:
            risk = tools.config.get("risk", {})
            schedule = tools.config.get("schedule", {})
            symbols = list(tools.config.get("symbols") or [])
            prompt += (
                "\n\n## 当前生效规则（以此为准）\n"
                f"- 单笔最大名义仓位：{float(risk.get('max_position_pct', 0)) * 100:.3f}%\n"
                f"- 日内最大亏损：{float(risk.get('max_daily_loss_pct', 0)) * 100:.3f}%\n"
                f"- 最大同时持仓：{int(risk.get('max_concurrent_positions', 0))} 笔\n"
                f"- 新开仓开始：{schedule.get('entry_start', '9:35')} ET\n"
                f"- 收盘前 {int(schedule.get('force_exit_minutes_before_close', 10))} 分钟强制退出\n"
                f"- 当前完整股票池（{len(symbols)} 只）：{', '.join(symbols)}\n"
                "- market_scan 始终扫描上述完整股票池；不要把某次回复中出现的部分股票误称为完整股票池\n"
                "- 用户询问股票池数量或名单时，调用 get_watchlist 获取权威结果\n"
                "- 不得凭模型知识猜日期、星期或开闭市；必须使用当前权威运行状态或 get_market_status\n"
                "- market_scan 只是即时信号快照，不能据此声称定时任务已扫描、订单已提交或成交"
            )
        if self.memory and self.memory.long_summaries:
            prompt += "\n\n## 历史对话摘要\n" + "\n".join(self.memory.long_summaries[-5:])
        return prompt

    def _status_report(self) -> str:
        """Agent 自检"""
        uptime_hours = int((time.time() - self._start_time) / 3600)
        parts = [
            f"Midas 运行状态",
            f"运行时长: {uptime_hours} 小时",
            f"对话记忆: {len(self.memory.short_term) if self.memory else 0} 条",
        ]

        if tools.ib and tools.ib.isConnected():
            try:
                account = tools.ib.managedAccounts()
                if account:
                    metrics = get_account_metrics(tools.ib, account[0])
                    net_liquidation = metrics.get("NetLiquidation")
                    if net_liquidation:
                        parts.append(
                            f"IB 连接: 正常 (净值 ${net_liquidation['value']:,.2f})"
                        )
                    else:
                        parts.append("IB 连接: 正常（账户数据同步中）")
            except Exception:
                parts.append("IB 连接: 异常")
        else:
            parts.append("IB 连接: 未连接")

        if tools.trader:
            parts.append(
                f"策略状态: {'暂停' if tools.trader.paused else '运行中'}"
            )
            parts.append(f"当前持仓: {len(tools.trader.open_trades)} 笔")

        # scheduler 状态
        if self.scheduler:
            try:
                jobs = self.scheduler.get_jobs()
                parts.append(f"定时任务: {len(jobs)} 个")
            except Exception:
                pass

        return "\n".join(parts)

    def _record(self, role: str, content: str):
        if self.memory:
            self.memory.add(role, content)
            if self.memory.needs_summary():
                try:
                    self.memory.summarize_range(
                        lambda msgs: llm.chat(msgs, model="mimo", max_tokens=256)
                    )
                except Exception:
                    pass

    def daily_review_with_llm(self) -> str:
        """盘后复盘"""
        if not self.experience:
            return "经验库未初始化"

        import sqlite3
        from contextlib import closing
        summary = self.experience.get_pnl_summary(days=1)
        if summary["total_trades"] == 0:
            return "今天没有成交。"

        with closing(sqlite3.connect(self.experience.db_path)) as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE exit_time IS NOT NULL "
                "AND pnl IS NOT NULL AND exit_time >= date('now') ORDER BY exit_time"
            ).fetchall()
            col_names = [d[1] for d in conn.execute("PRAGMA table_info(trades)")]
            trades = [dict(zip(col_names, r)) for r in rows]

        trade_text = ""
        for t in trades:
            trade_text += (
                f"- {t['symbol']} {t['direction']} "
                f"入场{t['entry_price']} 出场{t['exit_price']} "
                f"毛盈亏${t.get('gross_pnl', t.get('pnl', 0)):.2f} "
                f"佣金${t.get('commission', 0):.2f} "
                f"净盈亏${t.get('pnl', 0):.2f}\n"
            )

        prompt = (
            f"## 今日交易复盘\n\n"
            f"总成交 {summary['total_trades']} 笔, "
            f"胜{summary['wins']}/负{summary['losses']}, "
            f"胜率{summary['win_rate']}, 净盈亏${summary['total_pnl']}\n\n"
            f"{trade_text}\n"
            f"分析: 1)盈亏原因 2)策略表现 3)明日建议 4)权重调整建议。200字内。"
        )

        review = llm.analyze(prompt, model="deepseek", timeout=30.0)

        with sqlite3.connect(self.experience.db_path) as conn:
            for t in trades:
                conn.execute(
                    "UPDATE trades SET review=? WHERE id=?",
                    (f"[复盘]\n{review}", t["id"]),
                )
            conn.commit()

        return review
