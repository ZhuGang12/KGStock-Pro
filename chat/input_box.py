# -*- coding: utf-8 -*-
"""CCv2 自定义聊天输入框（st.components.v2.component）。

回传走 v2 trigger（单次 rerun 即焚，天然免重放去重）：
- submit  ← Enter/发送按钮，值=指令文本；
- action  ← ESC 系控制键，值="pause"|"abort"|"resume"。
动态数据（history/running）经 data 传入，渲染函数每次被调用时刷进模块级 S；
Enter/按钮发送不依赖 running 标志（执行中误发由服务端拒绝兜底），标志万一滞后只影响 ESC 语义。
"""
from __future__ import annotations

import streamlit as st

INPUT_HTML = """
<div class="kgwrap">
  <textarea id="kgTa" rows="1" placeholder="例如：在所有 A 股中找出民营企业…（/help 看命令）"></textarea>
  <button id="kgSend" type="button">发送</button>
  <div class="kghint" id="kgHint"></div>
</div>
"""

INPUT_CSS = """
/* left 只是兜底值：CCv2 无 iframe，position:fixed 相对整个浏览器视口，
   left:0 会被展开的侧栏盖住左缘；渲染函数里 syncLeft() 按主内容区实际左缘覆写 */
.kgwrap { position: fixed; bottom: 0; left: 0; right: 0; display: flex; gap: 8px;
  align-items: flex-end; padding: 10px 12px; background: #0a0a0a; border-top: 1px solid #222;
  font-family: 'Inter', -apple-system, sans-serif; z-index: 999; }
.kgwrap textarea { flex: 1; min-width: 0; resize: none; min-height: 38px; max-height: 160px;
  background: #161616; color: #f5f1eb; border: 1px solid #2a2a2a; border-radius: 8px;
  padding: 9px 12px; font-size: 15px; outline: none; }
.kgwrap textarea:focus { border-color: #ff5a1f; box-shadow: 0 0 0 1px #ff5a1f; }
.kgwrap button { background: #1a1a2e; color: #ff5a1f; border: 1px solid #ff5a1f;
  border-radius: 8px; padding: 9px 16px; cursor: pointer; }
.kghint { position: fixed; bottom: 74px; left: 14px; right: 14px; color: #ffb27a;
  font-size: 12.5px; white-space: pre-wrap; background: rgba(10,10,10,.85);
  border-radius: 6px; padding: 2px 6px; }
"""

INPUT_JS = """
// 跨渲染调用存活的可变状态（渲染函数被重复调用时只刷数据、不丢翻阅/暂停态）
const S = { navIdx: -1, draft: "", pausePending: false, history: [], running: false, autoFocused: false };

// 输入条左缘避让侧栏：fixed 定位相对整个浏览器视口，展开的侧栏会盖住左缘。两种布局都要让开——
//   ① 宽屏并排（dock）：主内容区被侧栏挤到右边，其 rect.left 即避让值；
//   ② 窄屏浮层（Streamlit 断点 md=768px 以下，低分辨率笔记本＋系统显示缩放的常见形态）：主区改成
//      绝对定位铺满视口、left 归零，侧栏变成盖在上面的抽屉，此时只有侧栏 rect.right 是真实遮挡宽度。
// 遮挡一律按**实际几何**判定（rect.width>0 且 rect.right>0）：收起态侧栏被 translateX(-width) 推出
// 视口、right<=0，天然不算遮挡。旧实现另设 aria-expanded==="true" 门槛——新版侧栏是覆盖式抽屉，
// 展开动画与锁定态下该属性会滞后/不同步，窄屏上正是因此漏算避让（＝输入条左缘被挡住的直接原因）。
// ResizeObserver 盯尺寸变化，MutationObserver 盯 aria-expanded/style/class（CSS 滑入动画不触发 RO，
// 属性变更后再延迟补算一次等动画落定）。L 跨渲染存活；syncLeft 幂等且值未变时不写样式。
const L = { ro: null, mo: null, root: null, timer: 0 };

// 真实遮挡宽度＝侧栏右缘；不可见或已平移出屏一律 0
function coverRight(doc) {
  const sb = doc.querySelector('[data-testid="stSidebar"], .stSidebar');
  if (!sb) return 0;
  const r = sb.getBoundingClientRect();
  return (r.width > 0 && r.right > 0) ? Math.round(r.right) : 0;
}

// 并排布局下主内容区左缘（浮层布局恒 0，交给 coverRight）；旧版 Streamlit 的容器名一并兜底
function mainLeft(doc) {
  let left = 0;
  for (const sel of ['[data-testid="stMain"]', '[data-testid="stAppViewContainer"]']) {
    const el = doc.querySelector(sel);
    if (el) left = Math.max(left, Math.round(el.getBoundingClientRect().left));
  }
  return left;
}

function syncLeft(root) {
  const doc = (root && root.ownerDocument) || document;
  const cover = coverRight(doc);
  let left = Math.max(cover, mainLeft(doc), 0);
  // 病理值上限＝给输入条至少留 320px，但**下限就是遮挡宽度**：窄屏宁可把输入条挤窄，
  // 也绝不 min 到遮挡宽度以下把它压回侧栏底下（旧写法 min(left, innerWidth-320) 在低分辨率屏必翻车）
  left = Math.min(left, Math.max(cover, window.innerWidth - 320));
  const wrap = root.querySelector(".kgwrap");
  if (wrap && wrap.dataset.kgLeft === String(left)) return;
  if (wrap) { wrap.dataset.kgLeft = String(left); wrap.style.left = left + "px"; }
  const hint = root.querySelector(".kghint");
  if (hint) hint.style.left = (left + 14) + "px";
}

function scheduleSync(root) {
  syncLeft(root);
  clearTimeout(L.timer);
  L.timer = setTimeout(() => syncLeft(root), 400); // 滑入/滑出动画落定后再算一次
}

function watchLayout(root) {
  const doc = (root && root.ownerDocument) || document;
  if (L.ro && L.root === root) return; // 已为当前组件实例挂好观察器
  if (L.ro) L.ro.disconnect();
  if (L.mo) L.mo.disconnect();
  L.root = root;
  L.ro = new ResizeObserver(() => scheduleSync(root));
  for (const sel of ['[data-testid="stMain"]', '[data-testid="stAppViewContainer"]',
                     '[data-testid="stSidebar"], .stSidebar']) {
    const el = doc.querySelector(sel);
    if (el) L.ro.observe(el);
  }
  L.mo = new MutationObserver(() => scheduleSync(root));
  L.mo.observe(doc.documentElement, {
    subtree: true, childList: true, attributes: true,
    attributeFilter: ["aria-expanded", "style", "class"],
  });
}

export default function (component) {
  const { data, setTriggerValue, parentElement } = component;
  S.history = (data && Array.isArray(data.history)) ? data.history : [];
  S.running = !!(data && data.running);
  const ta = parentElement.querySelector("#kgTa");
  const btn = parentElement.querySelector("#kgSend");
  const hint = parentElement.querySelector("#kgHint");
  if (!ta || !btn) return;
  watchLayout(parentElement); // 首次为实例挂观察器（重挂时换绑最新 shadow root）
  scheduleSync(parentElement); // 每次渲染都对齐一次左缘，观察器负责此后侧栏/窗口变化

  const showHint = (t) => { if (hint) hint.textContent = t || ""; };

  function send() {
    const text = ta.value.trim();
    // 不拦 running：执行中误发由服务端拒绝并提示，防 running 标志滞后把输入框锁死
    if (!text) return;
    setTriggerValue("submit", text);
    ta.value = ""; S.draft = ""; S.navIdx = -1;
  }

  function historyPrev() {
    if (S.navIdx === -1) { S.draft = ta.value; S.navIdx = S.history.length - 1; }
    else if (S.navIdx > 0) S.navIdx -= 1;
    if (S.navIdx >= 0 && S.navIdx < S.history.length) ta.value = S.history[S.navIdx];
  }

  function historyNext() {
    if (S.navIdx === -1) return;
    S.navIdx += 1;
    if (S.navIdx >= S.history.length) { S.navIdx = -1; ta.value = S.draft; }
    else ta.value = S.history[S.navIdx];
  }

  // on* 赋值（非 addEventListener）：渲染函数重复调用也不叠加监听器
  ta.onkeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return; // 中文输入法组合期一律不劫持
    if (!S.running && !S.pausePending) {
      if (e.key === "ArrowUp" && (ta.value === "" || S.navIdx !== -1)) {
        e.preventDefault(); historyPrev(); return;
      }
      if (e.key === "ArrowDown" && S.navIdx !== -1) {
        e.preventDefault(); historyNext(); return;
      }
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); return; }
      if (e.key === "Escape") { ta.value = ""; S.draft = ""; S.navIdx = -1; showHint(""); return; }
      return; // 空闲态：其余按键照常输入
    }
    // 执行中/暂停待命：ESC 与 Enter 是控制键，其余放行给 textarea
    if (e.key === "Escape") {
      e.preventDefault();
      if (!S.pausePending) {
        S.pausePending = true;
        showHint("⏸️ 正在暂停（当前步骤跑完后生效）——再按 ESC 中止 / Enter 恢复");
        setTriggerValue("action", "pause");
      } else {
        S.pausePending = false;
        showHint("🛑 已请求中止，回合收尾后可用 /continue 继续");
        setTriggerValue("action", "abort");
      }
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault(); // 执行中 Enter 不发送；暂停待命时=恢复
      if (S.pausePending) {
        S.pausePending = false;
        showHint("▶️ 已恢复执行");
        setTriggerValue("action", "resume");
      }
    }
  };

  btn.onclick = () => send();
  ta.onblur = () => { if (S.running && S.pausePending) ta.focus(); };
  // 首次加载即把焦点放到对话框（autoFocused 跨渲染只抢一次，之后不再打断用户）
  if (!S.autoFocused && !S.running) { ta.focus(); S.autoFocused = true; }
  if (S.running && document.activeElement !== ta) ta.focus(); // 执行开始自动聚焦，ESC 才到得了组件
}
"""

KG_CHAT_INPUT = st.components.v2.component(
    "kgchat.chat_input",
    html=INPUT_HTML,
    css=INPUT_CSS,
    js=INPUT_JS,
)


def _extract_value(result) -> dict | None:
    """ComponentResult → {"text"} / {"action"} / None（trigger 单次消费，无需去重）。"""
    if result is None:
        return None
    submit = getattr(result, "submit", None)
    if isinstance(submit, str) and submit.strip():
        return {"text": submit}
    action = getattr(result, "action", None)
    kind = action.get("kind") if isinstance(action, dict) else action
    if kind in ("pause", "abort", "resume"):
        return {"action": str(kind)}
    return None


def render_chat_input(history: list[str], *, running: bool):
    """挂载输入组件并返回本次回传值（{"text"}/{"action"}/None）。"""
    result = KG_CHAT_INPUT(
        key="kg_chat_input",
        data={"history": list(history or []), "running": bool(running)},
        height=96,
        on_submit_change=lambda: None,
        on_action_change=lambda: None,
    )
    return _extract_value(result)
