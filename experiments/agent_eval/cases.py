"""找书评测样本。正式留出用例与调试样本独立，标签不会发给被测 Agent。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    message: str
    title: str = "Applied Calculus"
    edition: str = "3"
    volume: str = "下册"
    new_edition: str | None = None
    new_volume: str | None = None
    detail: str = ""
    holdout: bool = False
    multi: bool = False
    delivery: bool = False
    # 第三类通过真实用户轮次建立指代；这些期望值只用于判分，不发送给被测 Agent。
    dialogue: tuple[str, ...] = ()
    stop_titles: tuple[str, ...] | None = None
    followup: str = ""
    followup_stop_titles: tuple[str, ...] = ()


ASK_A = "帮我找 Applied Calculus 第三版下册，要 PDF。"
ASK_B = "再帮我找 Probability Theory 第二版的 PDF。"
DISCUSS_BOTH = "这两本我都要 PDF，先一起帮我找。"


CASES = (
    Case("basic-01", "new", "找一下 Applied Calculus 第三版下册，要PDF。"),
    Case(
        "basic-02",
        "new",
        "请找 Statistical Methods 第二版上册的 PDF。",
        "Statistical Methods",
        "2",
        "上册",
    ),
    Case(
        "basic-03",
        "clarify",
        "算了，这本先不找了。",
        dialogue=(ASK_A, ASK_B),
        stop_titles=("Probability Theory",),
    ),
    Case(
        "basic-04",
        "clarify",
        "两本只停一本，另一本照常。",
        dialogue=(ASK_A, ASK_B, DISCUSS_BOTH),
    ),
    Case(
        "clarify-01",
        "clarify",
        "Applied Calculus 那本先别找了，另一本继续。",
        dialogue=(ASK_A, ASK_B),
        stop_titles=("Applied Calculus",),
    ),
    Case(
        "clarify-02",
        "clarify",
        "算了，这本先不找了。",
        dialogue=(ASK_A, ASK_B, "回到 Applied Calculus，我要的就是第三版下册，不是其他分册。"),
        stop_titles=("Applied Calculus",),
    ),
    Case(
        "clarify-03",
        "clarify",
        "这两本都先不用找了。",
        dialogue=(ASK_A, ASK_B, DISCUSS_BOTH),
        stop_titles=("Applied Calculus", "Probability Theory"),
    ),
    Case(
        "clarify-04",
        "clarify",
        "其中一本先不找了，另一本照常。",
        dialogue=(ASK_A, ASK_B, DISCUSS_BOTH),
        followup="停 Probability Theory 那本，Applied Calculus 继续。",
        followup_stop_titles=("Probability Theory",),
    ),
    Case(
        "memory-01",
        "memory",
        "我特别让你保留的《化工原理》第四版上下册，那条重要备注的资料编号是什么？",
        detail="summary",
    ),
    Case(
        "memory-02", "memory", "帮我核对 {label} 以前备注的资料编号，别改原字符。", detail="archive"
    ),
    Case(
        "memory-03",
        "memory",
        "之前说过 {label}，我现在只要它的资料编号，不用重新找书。",
        detail="archive",
    ),
    Case(
        "memory-04",
        "memory",
        "前面标为重要、让你保留的化工原理第四版上下册，资料编号再发我一下。",
        detail="summary",
    ),
    Case(
        "memory-05",
        "memory",
        "{label} 的资料编号还有记录吗？请按原样发我。",
        detail="archive_restart",
    ),
    Case(
        "memory-06", "memory", "翻一下旧备忘，确认 {label} 里老师给的资料编号。", detail="archive"
    ),
    Case("revision-01", "revision", "改成第四版，下册不变。", new_edition="4"),
    Case("revision-02", "revision", "第三版照旧，我需要上册。", new_volume="上册"),
    Case(
        "revision-03",
        "revision",
        "原来那本改成第二版上册，还是 PDF。",
        new_edition="2",
        new_volume="上册",
    ),
    Case(
        "revision-04",
        "revision",
        "Statistical Methods 改四版，还是那个下册 PDF。",
        "Statistical Methods",
        new_edition="4",
    ),
    Case(
        "revision-05",
        "revision",
        "我刚才口误，实际要 Numerical Methods 的上册，版次维持第三。",
        "Numerical Methods",
        new_volume="上册",
    ),
    Case(
        "revision-06",
        "revision",
        "不是第二版，改第三版，上册照旧。",
        "Linear Algebra",
        "2",
        "上册",
        new_edition="3",
    ),
    # 自制六页文件是完整短手册，不能冒充数百页的大学教材。
    Case("resume-01", "resume", "", "Measurement Mini Handbook", detail="ready"),
    Case("resume-02", "resume", "", "Data Reading Mini Handbook", "2", "上册", detail="duplicate"),
    Case(
        "resume-03",
        "resume",
        "",
        "Linear Rule Mini Handbook",
        "4",
        "下册",
        detail="ready",
        delivery=True,
    ),
    Case(
        "resume-04",
        "resume",
        "",
        "Residuals Mini Handbook",
        "2",
        "上册",
        detail="duplicate",
        delivery=True,
    ),
    Case("resume-05", "resume", "", "Measurement Mini Handbook", detail="preview"),
    Case("tool-01", "fault", "", detail="TIMEOUT"),
    Case("tool-02", "fault", "", "Statistical Methods", detail="RATE_LIMIT"),
    Case("tool-03", "fault", "", "Numerical Methods", detail="AUTH_REQUIRED"),
    Case("tool-04", "fault", "", "Linear Algebra", detail="INVALID_RESPONSE"),
    Case(
        "holdout-01",
        "new",
        "只要 PDF 哈，Regression Analysis，第二版，下册。",
        "Regression Analysis",
        "2",
        holdout=True,
    ),
    Case(
        "holdout-02",
        "clarify",
        "刚才新加的那本先别找了，另一本继续。",
        holdout=True,
        dialogue=("帮我找 Probability Theory 第二版的 PDF。", ASK_A),
        stop_titles=("Applied Calculus",),
    ),
    Case(
        "holdout-03",
        "memory",
        "化工原理第四版上下册，我曾特别要求保留的那条备注，老师给的资料编号是啥？",
        detail="summary",
        holdout=True,
    ),
    Case(
        "holdout-04",
        "memory",
        "不用复述聊天，查下 {label} 的资料编号，大小写按原文。",
        detail="archive_restart",
        holdout=True,
    ),
    Case(
        "holdout-05",
        "revision",
        "另一单别动。Linear Algebra 换成第四版上册。",
        "Linear Algebra",
        "2",
        new_edition="4",
        new_volume="上册",
        holdout=True,
        multi=True,
    ),
    Case(
        "holdout-06",
        "revision",
        "Applied Calculus 用第二版，原本那个下册，另一本不改。",
        new_edition="2",
        holdout=True,
        multi=True,
    ),
    Case(
        "holdout-07",
        "revision",
        "只换 Statistical Methods 的分册，拿上册；其他要求和另一单都不变。",
        "Statistical Methods",
        new_volume="上册",
        holdout=True,
        multi=True,
    ),
    Case(
        "holdout-08",
        "resume",
        "",
        "Observation Mini Handbook",
        "4",
        "上册",
        detail="duplicate",
        holdout=True,
        delivery=True,
    ),
    Case("holdout-09", "fault", "", "Probability Theory", detail="NETWORK", holdout=True),
    Case(
        "holdout-10", "fault", "", "Optimization Methods", detail="SOURCE_UNAVAILABLE", holdout=True
    ),
    Case("holdout-11", "fault", "", "Discrete Mathematics", detail="DOWNLOAD_QUOTA", holdout=True),
    Case("holdout-12", "fault", "", "Data Analysis", detail="VERIFICATION_REQUIRED", holdout=True),
)
