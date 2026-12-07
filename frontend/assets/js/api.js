(function () {
  const base = "";

  async function request(path, options) {
    const res = await fetch(base + path, {
      credentials: "include",
      headers: { "Content-Type": "application/json", ...(options && options.headers) },
      ...options,
    });
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch (e) {
      data = { raw: text };
    }
    if (res.status === 401) {
      // 会话过期/伪造：通知壳层回到登录页，禁止用任何已印批回执顶替
      window.dispatchEvent(new CustomEvent("yc:unauthorized", { detail: { path } }));
    }
    if (!res.ok) {
      const msg = (data && data.detail) || res.statusText || "请求失败";
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return data;
  }

  window.YarnApi = {
    login(username, password) {
      return request("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
    },
    logout() {
      return request("/api/auth/logout", { method: "POST" });
    },
    me() {
      return request("/api/auth/me");
    },
    listCones(q) {
      const qs = new URLSearchParams(q || {}).toString();
      return request("/api/cones" + (qs ? "?" + qs : ""));
    },
    getCone(id) {
      return request("/api/cones/" + id);
    },
    getTimeline(id) {
      return request("/api/cones/" + id + "/timeline");
    },
    listVats() {
      return request("/api/vats");
    },
    startVat(vat, lotId) {
      return request("/api/vats/" + encodeURIComponent(vat) + "/start", {
        method: "POST",
        body: JSON.stringify({ lot_id: lotId }),
      });
    },
    closeVat(vat, lotId) {
      return request("/api/vats/" + encodeURIComponent(vat) + "/close", {
        method: "POST",
        body: JSON.stringify({ lot_id: lotId }),
      });
    },
    signOutbound(lotId) {
      return request("/api/outbound/sign", {
        method: "POST",
        body: JSON.stringify({ lot_id: lotId }),
      });
    },
    listSlips() {
      return request("/api/outbound/slips");
    },
    // yc_f11 甲口径：捻度预填口，必须携带本签打印机吐纸回执
    prefillTwist(payload) {
      return request("/api/outbound/prefill-twist", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    // 打印机吐纸回执回调（与预填口同一原子事务）
    printReceipt(payload) {
      return request("/api/outbound/print-receipt", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    // 人工勾选已印：服务端硬闸拒绝，仅用于把“人工勾选无效”显式化
    manualMark(slipCode) {
      return request("/api/outbound/manual-mark", {
        method: "POST",
        body: JSON.stringify({ slip_code: slipCode, printed: true }),
      });
    },
    shiftBoard() {
      return request("/api/shift-board");
    },
    pendingCuts() {
      return request("/api/pending-cuts");
    },
    postMeters(id, upper, lower) {
      return request("/api/cones/" + id + "/meters", {
        method: "POST",
        body: JSON.stringify({
          upper_meters: upper,
          lower_meters: lower,
          bobbin_aligned: true,
        }),
      });
    },
  };
})();
