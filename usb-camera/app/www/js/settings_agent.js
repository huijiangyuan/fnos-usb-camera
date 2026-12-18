import {
  $,
  BASE_PATH,
  HISTORY_COLLAPSED_LIMIT,
  apiJson,
  formatUnixTimeShort,
  renderHistoryToggle,
  state,
  toast,
} from "./core.js";

export function populateAgentBindSelect(interfaces, selectedBind) {
  const sel = $("selAgentApiBind");
  if (!sel) return;
  const list =
    Array.isArray(interfaces) && interfaces.length > 0
      ? interfaces
      : [
          { ip: "0.0.0.0", ifname: "all", kind: "all", label: "0.0.0.0 — 所有网卡（局域网 / Tailscale / 本机均可连）" },
          { ip: "127.0.0.1", ifname: "lo", kind: "loopback", label: "127.0.0.1 — lo（仅 NAS 本机回环）" },
        ];
  const target = String(selectedBind || "0.0.0.0").trim() || "0.0.0.0";
  sel.innerHTML = "";
  const seen = new Set();
  list.forEach((it) => {
    const ip = String(it?.ip || "").trim();
    if (!ip) return;
    const opt = document.createElement("option");
    opt.value = ip;
    opt.textContent = it.label || `${ip} — ${it.ifname || "iface"}`;
    sel.appendChild(opt);
    seen.add(ip);
  });
  if (!seen.has(target)) {
    const opt = document.createElement("option");
    opt.value = target;
    opt.textContent = `${target}（当前离线 / 已保存）`;
    sel.appendChild(opt);
  }
  sel.value = target;
}

export function buildAgentSnippetUrls(agentData) {
  const origin = window.location.origin;
  const prefix = BASE_PATH || "";
  const gwBase = `${origin}${prefix}`;
  const gwMcp = `${gwBase}/mcp`;
  const gwOpenApi = `${gwBase}/api/agent/openapi.json`;
  const standaloneOn = $("chkAgentApiEnabled")
    ? Boolean($("chkAgentApiEnabled").checked)
    : Boolean(agentData?.enabled);
  const bind = ($("selAgentApiBind")?.value || agentData?.bind || "0.0.0.0").trim() || "0.0.0.0";
  const port = Number($("numAgentApiPort")?.value || agentData?.port || 8556) || 8556;
  const ifaces = Array.isArray(agentData?.interfaces) ? agentData.interfaces : [];

  let primaryBase = gwBase;
  const altBases = [];
  if (standaloneOn) {
    let host = "";
    if (bind !== "0.0.0.0") {
      host = bind;
    } else {
      const winHost = window.location.hostname || "";
      const reachable = ifaces.filter((it) => ["tailscale", "vpn", "lan"].includes(it.kind) && it.ip);
      if (winHost && !winHost.endsWith(".fnos.net")) {
        host = winHost;
      } else if (reachable.length > 0) {
        host = reachable[0].ip;
      } else {
        host = winHost || "NAS_IP";
      }
      reachable.forEach((it) => {
        if (it.ip !== host) {
          const url = `http://${it.ip}:${port}`;
          if (!altBases.some((a) => a.base === url)) {
            altBases.push({ label: it.label || it.ifname || it.ip, base: url });
          }
        }
      });
    }
    primaryBase = `http://${host}:${port}`;
  }

  return {
    mcpUrl: `${primaryBase}/mcp`,
    openApiUrl: `${primaryBase}/api/agent/openapi.json`,
    restBase: primaryBase,
    gwMcpUrl: gwMcp,
    gwOpenApiUrl: gwOpenApi,
    standaloneOn,
    bind,
    port,
    altBases,
  };
}

export function buildAgentPromptText(urls, tokenVal) {
  const tok = tokenVal || "<在此替换为生成的Token>";
  const stPayload = state.statusPayload || {};
  const st = stPayload.settings || {};
  const agentState = state.lastAgentData || stPayload.agent || {};
  const cams = Array.isArray(state.cameras) ? state.cameras : [];
  const defaultCam = cams.find((c) => c.device === state.selectedDevice) || cams[0] || null;
  const defaultDev = defaultCam ? defaultCam.device : "/dev/video0";
  const anyPtz = cams.some((c) => Boolean(c?.ptz?.supported));

  const unsavedChanged =
    Boolean(stPayload.settings) &&
    (urls.standaloneOn !== Boolean(st.agent_api_enabled) ||
      urls.bind !== String(st.agent_api_bind || "0.0.0.0") ||
      urls.port !== Number(st.agent_api_port ?? 8556));

  const modeDesc = urls.standaloneOn
    ? `独立 TCP 端口直连（监听网卡 \`${urls.bind}\`，端口 \`${urls.port}\`）`
    : "未开启独立 TCP 端口（注意：飞牛统一网关 /app/usb-camera 会校验 NAS 登录态，外部 Agent 直接携带 Bearer Token 会被网关返回 invalid token；请先开启独立端口并通过 Tailscale / 局域网 / 自建 HTTPS 反代直连）";
  const unsavedLine = unsavedChanged
    ? "\n- 注：当前独立端口配置有未保存修改，请先点击页面底部「保存设置」使其生效。"
    : "";
  const altLines =
    urls.altBases.length > 0
      ? urls.altBases.map((a) => `  - ${a.label}: ${a.base}/mcp`).join("\n")
      : "";
  const altBlock = altLines ? `\n- 其他可用直连网卡：\n${altLines}` : "";

  const embedActive = Boolean($("chkAgentEmbedNewSecret")?.checked && state.lastCreatedAgentSecret);
  const scopeRank = { readonly: 1, arming: 2, admin: 3 };
  const scopeDescMap = {
    readonly: "readonly（只读查看状态、时间轴与实时抓拍；布防/录像/云台修改会返回 403）",
    arming: "arming（含全部查询/抓拍，以及布防切换、AI 开关、手动录像与云台控制）",
    admin: "admin（完整只读、抓拍、布防、录像与云台控制权限）",
  };
  const tokenList = Array.isArray(agentState.tokens) ? agentState.tokens : [];
  let effectiveScope = "";
  if (embedActive && state.lastCreatedAgentScope) {
    effectiveScope = state.lastCreatedAgentScope;
  } else if (tokenList.length > 0) {
    effectiveScope = tokenList.reduce((best, item) => {
      const s = String(item?.scope || "readonly");
      return (scopeRank[s] || 0) >= (scopeRank[best] || 0) ? s : best;
    }, "readonly");
  }
  const scopeSummary = effectiveScope
    ? `${scopeDescMap[effectiveScope] || effectiveScope}${!embedActive && tokenList.length > 1 ? `（当前共 ${tokenList.length} 个有效令牌，以上为最高权限）` : ""}`
    : "尚未创建有效令牌（请先在「Agent 访问」生成 Bearer Token 并替换上方占位符）";

  const camLines =
    cams.length > 0
      ? cams.map((c) => `- ${c.name || "USB 摄像头"}（\`${c.device}\`${c.ptz?.supported ? "，支持云台 PTZ" : "，无云台"}）`)
      : ["- 当前暂未检测到在线 USB 摄像头（调用前请先执行 list_cameras 确认设备挂载）"];

  const motionStatus = `${st.motion_enabled ? "已开启" : "未开启"}${st.motion_background_armed ? "（含后台持续布防）" : ""}${st.motion_schedule_enabled ? `，定时 ${st.motion_schedule_start || "08:00"}-${st.motion_schedule_end || "22:00"}` : ""}`;
  const aiTargets = Array.isArray(st.ai_targets) && st.ai_targets.length ? st.ai_targets.join(" / ") : "无";
  const aiStatus = `${st.ai_enabled ? "已开启" : "未开启"}（${stPayload.ai?.ready ? "引擎与模型已就绪" : "引擎或模型未就绪"}，检测目标：${aiTargets}）`;
  const recMode = st.record_schedule_mode === "continuous" ? "全时录像" : "仅画面变化录像";
  const recStatus = st.record_schedule_enabled
    ? `已开启（${st.record_schedule_start || "08:00"}-${st.record_schedule_end || "22:00"}，${recMode}）`
    : "未开启";
  const rtspStatus = st.rtsp_enabled ? `已开启（端口 ${st.rtsp_port ?? 8554}）` : "未开启";
  const enabledChannels = [];
  if (st.notify_wecom_enabled) enabledChannels.push("企业微信");
  if (st.notify_feishu_enabled) enabledChannels.push("飞书 Webhook");
  if (st.notify_feishu_app_enabled) enabledChannels.push("飞书自建应用");
  if (st.notify_feishu_bot_enabled) enabledChannels.push("飞书长连接机器人");
  const notifyStatus = enabledChannels.length ? enabledChannels.join("、") : "未启用";

  const ptzNote = anyPtz ? "" : "（当前已接入摄像头不支持 PTZ）";

  return [
    "你现在可以接入并控制我的飞牛 NAS「USB 摄像头」监控系统。以下信息已按当前设备与系统配置自动生成：",
    "",
    "## 1. 接入端点与鉴权",
    `- 当前接入方式：${modeDesc}${unsavedLine}`,
    `- MCP (Streamable HTTP JSON-RPC 2.0)：${urls.mcpUrl}`,
    `- OpenAPI 3.0 描述文件：${urls.openApiUrl}`,
    `- REST API 基址：${urls.restBase}`,
    `- 鉴权请求头：Authorization: Bearer ${tok}`,
    `- 令牌权限说明：${scopeSummary}${altBlock}`,
    "",
    "## 2. 当前已接入摄像头",
    ...camLines,
    "",
    "## 3. 当前系统运行策略",
    `- 移动侦测：${motionStatus}`,
    `- AI 人形/宠物识别：${aiStatus}`,
    `- 定时录像：${recStatus}`,
    `- RTSP / go2rtc 推流：${rtspStatus}`,
    `- 主动告警通道：${notifyStatus}`,
    "",
    "## 4. 工具清单与调用格式",
    `- 查询设备列表：\`list_cameras\` ｜ \`GET ${urls.restBase}/api/agent/cameras\``,
    `- 查询实时状态：\`get_camera_status\` ｜ \`GET ${urls.restBase}/api/agent/status?device=${encodeURIComponent(defaultDev)}\``,
    `- 实时抓拍识图：\`capture_snapshot\` ｜ \`POST ${urls.restBase}/api/agent/snapshot\`，Body: \`{"device":"${defaultDev}","save_to_nas":false}\`（MCP 直接返回 Base64 JPEG 图片块）`,
    `- 查询时间轴事件：\`query_timeline\` ｜ \`GET ${urls.restBase}/api/agent/timeline?date=YYYY-MM-DD&tags=ai_person,ai_pet,motion&limit=20\``,
    `- 切换布防/AI（需 arming）：\`set_arming\` ｜ \`POST ${urls.restBase}/api/agent/arming\`，Body: \`{"motion_enabled":true,"motion_background_armed":true,"ai_enabled":true}\``,
    `- 启停手动录像（需 arming）：\`start_recording\` / \`stop_recording\` ｜ \`POST ${urls.restBase}/api/agent/record/start\` 与 \`/stop\`，Body: \`{"device":"${defaultDev}"}\``,
    `- 云台控制（需 arming）${ptzNote}：\`control_ptz\` ｜ \`POST ${urls.restBase}/api/agent/ptz\`，Body: \`{"device":"${defaultDev}","action":"left|right|up|down|zoom_in|zoom_out|reset"}\``,
    "",
    "## 5. 快速连通性自检（curl）",
    `\`\`\`bash\ncurl -sS -H "Authorization: Bearer ${tok}" "${urls.restBase}/api/agent/status?device=${encodeURIComponent(defaultDev)}"\n\`\`\``,
    "",
    "## 6. 操作约定",
    "1. 询问实时画面、门口快递或人员/宠物情况时，请先调用 `capture_snapshot` 抓图并基于画面直接回答。",
    "2. 询问今日监控动态或告警记录时，请调用 `query_timeline` 汇总事件次数、时间段与标签。",
    "3. 涉及撤防、关闭 AI 识别或停止录像等降低安防覆盖的操作，除非用户指令明确，否则执行前先向用户确认。",
  ].join("\n");
}

export function refreshAgentSnippets(agentData) {
  const data = agentData || state.lastAgentData || {};
  const urls = buildAgentSnippetUrls(data);
  const embed = Boolean($("chkAgentEmbedNewSecret")?.checked && state.lastCreatedAgentSecret);
  const tokStr = embed ? state.lastCreatedAgentSecret : "<在此替换为生成的Token>";
  if ($("agentOpenApiUrl")) $("agentOpenApiUrl").textContent = urls.openApiUrl;
  if ($("agentMcpSnippet")) {
    const mcpObj = {
      mcpServers: {
        "fnos-usb-camera": {
          transport: "streamable-http",
          url: urls.mcpUrl,
          headers: {
            Authorization: `Bearer ${tokStr}`,
          },
        },
      },
    };
    $("agentMcpSnippet").textContent = JSON.stringify(mcpObj, null, 2);
  }
  if ($("agentPromptSnippet")) {
    $("agentPromptSnippet").textContent = buildAgentPromptText(urls, tokStr);
  }
}

export function renderAgentStatus(agentData, syncSnippets = false) {
  const data = agentData || {};
  state.lastAgentData = data;
  const srv = data.server || {};
  const listening = Boolean(srv.listening ?? srv.running);
  const listenErr = srv.error || srv.last_error || "";
  const badge = $("agentListenerBadge");
  if (badge) {
    if (listenErr) {
      badge.textContent = "端口冲突/异常";
      badge.className = "status-badge err";
    } else if (data.enabled && listening) {
      badge.textContent = `独立监听 :${data.port}`;
      badge.className = "status-badge ready";
    } else if (data.enabled) {
      badge.textContent = "待启动";
      badge.className = "status-badge warn";
    } else {
      badge.textContent = "未开启独立端口";
      badge.className = "status-badge";
    }
  }
  const errEl = $("agentListenError");
  if (errEl) {
    errEl.hidden = !listenErr;
    errEl.textContent = listenErr;
  }

  const tokens = Array.isArray(data.tokens) ? data.tokens : [];
  if (tokens.length === 0 && state.lastCreatedAgentSecret) {
    state.lastCreatedAgentSecret = "";
    state.lastCreatedAgentScope = "";
    if ($("agentNewSecretBox")) $("agentNewSecretBox").hidden = true;
  }
  const sumEl = $("agentTokenSummary");
  if (sumEl) sumEl.textContent = `共 ${tokens.length} 个有效令牌`;

  const tokList = $("agentTokenList");
  if (tokList) {
    tokList.innerHTML = "";
    if (tokens.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted small";
      empty.textContent = "暂无访问令牌，请在上方生成 Bearer Token 后接入外部 Agent。";
      tokList.appendChild(empty);
    } else {
      const scopeNames = { readonly: "只读", arming: "布防/录像", admin: "完全控制" };
      tokens.forEach((tk) => {
        const row = document.createElement("div");
        row.className = "agent-token-row";
        const meta = document.createElement("div");
        meta.className = "agent-token-meta";
        const top = document.createElement("div");
        top.className = "agent-token-top";
        const nameEl = document.createElement("strong");
        nameEl.textContent = tk.name || "Agent Token";
        const scEl = document.createElement("span");
        scEl.className = "agent-scope-pill";
        scEl.textContent = scopeNames[tk.scope] || tk.scope;
        const pfxEl = document.createElement("code");
        pfxEl.textContent = tk.prefix || "usbc_***";
        top.append(nameEl, scEl, pfxEl);

        const sub = document.createElement("div");
        sub.className = "muted small";
        const usedInfo = tk.last_used_at ? `最近使用 ${formatUnixTimeShort(tk.last_used_at)} (${tk.call_count ?? 0}次)` : "尚未使用";
        sub.textContent = `创建于 ${formatUnixTimeShort(tk.created_at)} · ${usedInfo}`;
        meta.append(top, sub);

        const revBtn = document.createElement("button");
        revBtn.type = "button";
        revBtn.className = "btn btn-danger btn-sm";
        revBtn.textContent = "吊销";
        revBtn.addEventListener("click", async () => {
          revBtn.disabled = true;
          try {
            const res = await apiJson(`/api/agent/admin/tokens?id=${encodeURIComponent(tk.id)}`, {
              method: "DELETE",
            });
            if (res.agent) renderAgentStatus(res.agent, true);
            toast(`已吊销令牌：${tk.name}`);
          } catch (err) {
            toast(`吊销失败: ${err.message}`, "err");
            revBtn.disabled = false;
          }
        });
        row.append(meta, revBtn);
        tokList.appendChild(row);
      });
    }
  }

  if (syncSnippets || ($("agentOpenApiUrl") && $("agentOpenApiUrl").textContent === "-")) {
    refreshAgentSnippets(data);
  }

  const auditList = $("agentAuditList");
  const auditToggleWrap = $("agentAuditToggleWrap");
  if (auditList) {
    auditList.innerHTML = "";
    const audits = Array.isArray(data.audit) ? data.audit : [];
    if (audits.length === 0) {
      renderHistoryToggle(auditToggleWrap, auditList, 0, false, () => {});
      const empty = document.createElement("div");
      empty.className = "muted small";
      empty.textContent = "暂无 Agent 接口调用记录";
      auditList.appendChild(empty);
    } else {
      const visibleAudits = state.agentAuditExpanded ? audits : audits.slice(0, HISTORY_COLLAPSED_LIMIT);
      visibleAudits.forEach((au) => {
        const row = document.createElement("div");
        row.className = "notify-hist-item";
        const meta = document.createElement("div");
        meta.className = "notify-hist-meta";
        const top = document.createElement("div");
        top.className = "notify-hist-top";
        const nmEl = document.createElement("strong");
        nmEl.textContent = au.token_name || "Agent";
        const toolEl = document.createElement("span");
        toolEl.textContent = `${String(au.protocol || "rest").toUpperCase()} · ${au.action || "-"}`;
        const tmEl = document.createElement("span");
        tmEl.className = "muted";
        tmEl.textContent = au.time_str || "";
        top.append(nmEl, toolEl, tmEl);
        const msgEl = document.createElement("div");
        msgEl.className = "notify-hist-msg";
        msgEl.textContent = au.summary || "";
        meta.append(top, msgEl);
        const resEl = document.createElement("span");
        resEl.className = au.ok ? "notify-badge-ok" : "notify-badge-fail";
        resEl.textContent = au.ok ? "允许" : "拒绝";
        row.append(meta, resEl);
        auditList.appendChild(row);
      });
      renderHistoryToggle(auditToggleWrap, auditList, audits.length, state.agentAuditExpanded, () => {
        state.agentAuditExpanded = !state.agentAuditExpanded;
        renderAgentStatus(state.lastAgentData || {}, false);
      });
    }
  }
}
