(function () {
  // yc_f11 甲口径页面：未吐纸前捻度预填框恒为空、不展示灰色数字；
  // 正式捻度栏只在吐纸回执事务成功后渲染；人工勾选只触发被服务端拒绝的硬闸。
  window.OutboundDesk = {
    data() {
      return {
        lots: [],
        slips: [],
        lotId: null,
        twistDraft: {},
        manualFlag: {},
        busy: {},
        err: "",
        ok: "",
        timer: null,
      };
    },
    computed: {
      selectableLots() {
        return this.lots.filter((l) => l.status === "finished" || l.status === "dyed");
      },
    },
    methods: {
      async refresh(silent) {
        try {
          const [c, s] = await Promise.all([YarnApi.listCones(), YarnApi.listSlips()]);
          this.lots = c.items || [];
          this.slips = s.items || [];
          // 按签号保留正在输入的草稿；新签的草稿初始为空串（框内无任何灰字）
          const drafts = {};
          this.slips.forEach((sl) => {
            drafts[sl.slip_code] =
              this.twistDraft[sl.slip_code] != null ? this.twistDraft[sl.slip_code] : "";
          });
          this.twistDraft = drafts;
        } catch (e) {
          if (!silent) this.err = e.message;
        }
      },
      async sign() {
        this.err = "";
        this.ok = "";
        if (!this.lotId) {
          this.err = "请选择可出库纱批";
          return;
        }
        try {
          const r = await YarnApi.signOutbound(this.lotId);
          this.ok = "出库签 " + r.slip_code + " 已盖签壳；签纸未吐前捻度栏保持空白";
          await this.refresh();
        } catch (e) {
          this.err = e.message;
        }
      },
      newReceiptId(s) {
        return (
          "RCP-" +
          s.id +
          "-" +
          Date.now().toString(36) +
          "-" +
          Math.random().toString(36).slice(2, 7)
        );
      },
      async commitReceipt(s) {
        this.err = "";
        this.ok = "";
        const raw = (this.twistDraft[s.slip_code] || "").toString().trim();
        let twist = null;
        if (raw !== "") {
          twist = Number(raw);
          if (!Number.isFinite(twist) || twist <= 0) {
            this.err = "捻度须为正数；留空则由服务端按本纱批目标捻度写入，禁止抄邻批";
            return;
          }
        }
        this.busy = { ...this.busy, [s.slip_code]: true };
        try {
          // 这一步就是「吐纸回执 + 捻度写入 + 已印标记」的同一事务口
          const r = await YarnApi.prefillTwist({
            slip_code: s.slip_code,
            twist_value: twist,
            receipt_id: this.newReceiptId(s),
            paper_ejected: true,
          });
          this.twistDraft[s.slip_code] = "";
          this.ok =
            "吐纸回执 " + r.receipt_id + " 已入账：" + s.slip_code +
            " 正式捻度栏写入 " + r.twist_value + " cpm";
          await this.refresh(true);
        } catch (e) {
          this.err = e.message;
        } finally {
          this.busy = { ...this.busy, [s.slip_code]: false };
        }
      },
      async onManualMark(s) {
        // 人工勾选不具备任何已印效力：调用服务端硬闸并把勾选复位
        try {
          await YarnApi.manualMark(s.slip_code);
        } catch (e) {
          this.err = "人工勾选已印无效：" + e.message;
        }
        this.manualFlag = { ...this.manualFlag, [s.slip_code]: false };
      },
      fmtTwist(v) {
        return v == null ? "" : String(Number(v));
      },
    },
    mounted() {
      this.refresh();
      // 跨账号场景：出库页停留时轮询，打印岗吐纸回执到达后自动刷新正式栏
      this.timer = setInterval(() => this.refresh(true), 5000);
    },
    beforeUnmount() {
      if (this.timer) clearInterval(this.timer);
    },
    template: `
      <div class="panel">
        <div class="panel-head">出库签台 · 未印前捻度栏禁预填</div>
        <div style="padding:16px;display:flex;gap:12px;flex-wrap:wrap;align-items:center">
          <select v-model="lotId" style="padding:8px;border-radius:8px;min-width:240px">
            <option :value="null">选择可出库纱批</option>
            <option v-for="l in selectableLots" :key="l.id" :value="l.id">{{ l.lot_code }} · {{ l.color_name }}</option>
          </select>
          <button class="btn btn-primary" @click="sign">盖出库签（仅签壳）</button>
          <button class="btn" @click="refresh()">刷新</button>
          <span class="err" v-if="err">{{ err }}</span>
          <span style="color:var(--ok)" v-if="ok">{{ ok }}</span>
        </div>
        <div class="rule-note">
          规则：签纸未吐出（打印机卡纸）前，正式捻度栏保持空白，预填框内容不会提前写入；
          已印标记只由打印机吐纸回执改写，人工勾选无效；其他纱批（如青瓷色批）的目标捻度不得抄入本签。
        </div>
        <div class="table-wrap">
          <table class="data">
            <thead>
              <tr>
                <th>签号</th><th>纱批</th><th>正式捻度栏</th><th>吐纸回执</th>
                <th>捻度预填框（未印保持空白）</th><th>人工勾选</th><th>回执操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in slips" :key="s.id" :class="{ 'row-printed': s.paper_ejected }">
                <td>{{ s.slip_code }}</td>
                <td>{{ s.lot_code || s.lot_id }}<div class="lot-meta">{{ s.color_name || '' }}</div></td>
                <td class="twist-cell">
                  <span v-if="s.twist_value != null" class="twist-official">{{ fmtTwist(s.twist_value) }} cpm</span>
                  <span v-else class="twist-blank" aria-label="正式捻度栏空白"></span>
                </td>
                <td>
                  <span class="badge" :class="s.paper_ejected ? 'badge-ok' : 'badge-warn'">
                    {{ s.paper_ejected ? '已吐纸' : '未吐纸' }}
                  </span>
                  <div class="lot-meta" v-if="s.receipt_id">{{ s.receipt_id }}</div>
                </td>
                <td>
                  <input class="twist-prefill" type="number" step="0.1" min="0" inputmode="decimal" :data-slip="s.slip_code" :aria-label="'捻度预填框 ' + s.slip_code" v-model="twistDraft[s.slip_code]" :disabled="!!s.paper_ejected" />
                </td>
                <td>
                  <input type="checkbox" class="manual-check" :aria-label="'人工勾选已印 ' + s.slip_code" v-model="manualFlag[s.slip_code]" @change="onManualMark(s)" />
                  <span class="lot-meta">勾选已印(无效)</span>
                </td>
                <td>
                  <button class="btn btn-primary" @click="commitReceipt(s)" :disabled="busy[s.slip_code] || !!s.paper_ejected">
                    {{ s.paper_ejected ? '已回执' : '吐纸回执并写入' }}
                  </button>
                </td>
              </tr>
              <tr v-if="!slips.length">
                <td colspan="7" style="padding:18px;color:var(--muted)">暂无出库签：先选择纱批盖签</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    `,
  };
})();
