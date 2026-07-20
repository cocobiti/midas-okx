"""
LLM 多模型封装 v2

模型分工：
- MiMo V2.5 (mimo-v2): 日常对话、意图理解，支持 function calling
- DeepSeek V4 Pro: 盘后复盘分析、深度推理
- Gemini 3.1 Flash Lite: 辅助信号判断

降级策略：
- MiMo → DeepSeek → 返回错误信息
- Gemini 超限(500 RPD) → 自动降至 MiMo
"""

import os
from datetime import datetime
from zoneinfo import ZoneInfo
from openai import OpenAI
from dotenv import load_dotenv
import json
import re as _re

load_dotenv()


# ─── Gemini 日调用计数（应用层保护） ───
class GeminiRateGuard:
    def __init__(self, daily_limit=500):
        self.daily_limit = daily_limit
        self.count = 0
        self.reset_date = self._new_york_date()

    @staticmethod
    def _new_york_date() -> str:
        return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

    def check(self) -> bool:
        today = self._new_york_date()
        if today != self.reset_date:
            self.count = 0
            self.reset_date = today
        self.count += 1
        return self.count <= self.daily_limit


gemini_guard = GeminiRateGuard(daily_limit=500)


class LLM:
    """三模型封装"""

    def __init__(self):
        # MiMo
        self.mimo = OpenAI(
            api_key=os.getenv("MIMO_API_KEY"),
            base_url=os.getenv("MIMO_BASE_URL", "https://api.xiaomimimo.com/v1"),
        )
        self.mimo_model = os.getenv("MIMO_MODEL", "mimo-v2.5")
        self.mimo_analyze_model = os.getenv("MIMO_ANALYZE_MODEL", "mimo-v2.5-pro")

        # DeepSeek
        self.deepseek = OpenAI(
            api_key=os.getenv("DEEPSEEK_API_KEY"),
            base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
        )
        self.ds_model = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
        self.ds_analyze_model = os.getenv("DEEPSEEK_ANALYZE_MODEL", "deepseek-v4-pro")

        # Gemini
        self.gemini = OpenAI(
            api_key=os.getenv("GEMINI_API_KEY"),
            base_url=os.getenv(
                "GEMINI_BASE_URL",
                "https://generativelanguage.googleapis.com/v1beta/openai/",
            ),
        )
        self.gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")

    def chat(
        self,
        messages: list,
        model: str = "mimo",
        max_tokens: int = 512,
        timeout: float = 10.0,
    ) -> str:
        """简单对话，无 function calling"""
        client, model_name = self._pick_client(model)
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.7,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            return resp.choices[0].message.content or ""
        except Exception:
            # 降级链：指定模型 → DeepSeek → MiMo
            if model != "deepseek":
                try:
                    return self.chat(messages, model="deepseek", max_tokens=max_tokens)
                except Exception:
                    pass
            return "模型暂时不可用，请稍后重试。"

    def analyze(self, prompt: str, model: str = "deepseek", timeout: float = 30.0) -> str:
        """分析任务（盘前/复盘）"""
        client, model_name = self._pick_client(model)
        if model == "deepseek":
            model_name = getattr(self, "ds_analyze_model", model_name)
        elif model == "mimo":
            model_name = getattr(self, "mimo_analyze_model", model_name)
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=1024,
                timeout=timeout,
            )
            return resp.choices[0].message.content or ""
        except Exception:
            if model == "gemini":
                return self.analyze(prompt, model="mimo", timeout=timeout)
            elif model == "deepseek":
                return self.analyze(prompt, model="mimo", timeout=timeout)
            return ""

    def analyze_dual(self, prompt: str, timeout: float = 30.0) -> dict:
        """双模型并发分析，返回各自的结果"""
        import concurrent.futures
        results = {"deepseek": "", "mimo": ""}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            f1 = executor.submit(self.analyze, prompt, "deepseek", timeout)
            f2 = executor.submit(self.analyze, prompt, "mimo", timeout)
            try:
                results["deepseek"] = f1.result(timeout=timeout+2)
            except Exception:
                pass
            try:
                results["mimo"] = f2.result(timeout=timeout+2)
            except Exception:
                pass
        return results

    @staticmethod
    def extract_json(text: str) -> dict:
        """从 LLM 响应中健壮地提取 JSON，容忍 markdown 包裹和解释文字"""
        if not text:
            return {}
        # 1. 直接尝试
        try:
            return json.loads(text.strip())
        except Exception:
            pass
        # 2. 去除 markdown code fence
        cleaned = _re.sub(r'^```(?:json)?\s*', '', text.strip(), flags=_re.MULTILINE)
        cleaned = _re.sub(r'```\s*$', '', cleaned.strip(), flags=_re.MULTILINE)
        try:
            return json.loads(cleaned.strip())
        except Exception:
            pass
        # 3. 正则提取第一个 {...} 块
        m = _re.search(r'\{[^{}]+\}', text)
        if m:
            try:
                return json.loads(m.group())
            except Exception:
                pass
        # 4. 兜底返回空
        return {}

    def _pick_client(self, model: str) -> tuple:
        """选择 client，Gemini 走限流"""
        if model == "deepseek":
            return self.deepseek, self.ds_model
        elif model == "gemini":
            if gemini_guard.check():
                return self.gemini, self.gemini_model
            return self.mimo, self.mimo_model
        return self.mimo, self.mimo_model


llm = LLM()
