/* ViewFloatLane · 浮选页（corkfloat-01 主切口）
 * 液位灯 → 达线证明 → 液位曲线 → 正式密度点，全链以 /api/float/level/status
 * 返回的 gate.recordable 为唯一可记口径：未达线时按钮禁用并显式提示，
 * 绝不把「未达线」显示成「可记」。 */
const ViewFloatLane = {
  props: ["canWrite"],
  data() {
    return {
      blanks: [],
      tanks: [],
      runs: [],
      seals: [],
      status: null,
      mirages: [],
      err: "",
      msg: "",
      busy: false,
      lv: { run_id: null, level_mm: 1600, line_mm: 1500, source: "manual", note: "" },
      cv: { curve_code: "" },
      dp: { seal_code: "", run_id: null, measured_rd: 230, density_grade: "中档", note: "" },
    };
  },
  computed: {
    gate() {
      return this.status && this.status.gate ? this.status.gate : null;
    },
    recordable() {
      return !!(this.gate && this.gate.recordable);
    },
    levelPct() {
      const s = this.status;
      if (!s || !s.line_mm) return 0;
      const lv = s.level_mm == null ? 0 : Number(s.level_mm);
      return Math.max(0, Math.min(100, Math.round((lv / Number(s.line_mm)) * 100)));
    },
    curveGeom() {
      const pts = (this.status && this.status.samples) || [];
      const line = this.status ? Number(this.status.line_mm) : 0;
      if (!pts.length) return { points: "", lineY: 100, has: false, W: 320, H: 130 };
      const vals = pts.map((p) => Number(p.level_mm));
      let lo = Math.min.apply(null, vals.concat([line]));
      let hi = Math.max.apply(null, vals.concat([line]));
      if (hi - lo < 1) { hi += 1; lo -= 1; }
      const pad = (hi - lo) * 0.12;
      lo -= pad; hi += pad;
      const W = 320, H = 130, P = 20;
      const x = (i) => P + (pts.length === 1 ? (W - 2 * P) / 2 : (i * (W - 2 * P)) / (pts.length - 1));
      const y = (v) => H - P - ((v - lo) / (hi - lo)) * (H - 2 * P);
      const points = pts
        .map((p, i) => x(i).toFixed(1) + "," + y(Number(p.level_mm)).toFixed(1))
        .join(" ");
      return { points, lineY: y(line).toFixed(1), has: true, W, H };
    },
  },
  async mounted() {
    await this.reload();
    await this.loadMirages();
  },
  methods: {
    async reload() {
      try {
        const [b, t, r, s] = await Promise.all([
          CorkApi.blanks(),
          CorkApi.tanks(),
          CorkApi.runs(),
          CorkApi.json("/api/float/seals"),
        ]);
        this.blanks = b.items || [];
        this.tanks = t.items || [];
        this.runs = r.items || [];
        this.seals = s.items || [];
        if (!this.lv.run_id && this.runs.length) this.selectRun(this.runs[0].id);
        this.err = "";
      } catch (e) {
        this.err = e.message;
      }
    },
    selectRun(id) {
      this.lv.run_id = id ? Number(id) : null;
      this.dp.run_id = this.lv.run_id;
      this.cv.curve_code = "";
      this.msg = "";
      this.loadGate();
    },
    async loadGate() {
      if (!this.lv.run_id) { this.status = null; return; }
      try {
        const r = await CorkApi.json("/api/float/level/status?run_id=" + encodeURIComponent(this.lv.run_id));
        this.status = r.data;
        if (this.status && this.status.line_mm != null) this.lv.line_mm = this.status.line_mm;
      } catch (e) {
        this.err = e.message;
      }
    },
    async loadMirages() {
      try {
        const r = await CorkApi.cfMirages();
        this.mirages = r.items || [];
      } catch (_) { /* 巡检灯位静默降级，不挡主流程 */ }
    },
    async doProof() {
      if (!this.canWrite) return;
      this.err = ""; this.msg = ""; this.busy = true;
      try {
        const r = await CorkApi.levelProof({
          run_id: this.lv.run_id,
          level_mm: Number(this.lv.level_mm),
          line_mm: Number(this.lv.line_mm),
          source: this.lv.source || "manual",
          note: this.lv.note,
        });
        this.msg = "达线证明已出具：" + r.item.proof_code;
        await this.loadGate();
        await this.loadMirages();
      } catch (e) {
        this.err = e.message;
        await this.loadGate();
        await this.loadMirages();
      } finally {
        this.busy = false;
      }
    },
    async doCloseCurve() {
      if (!this.canWrite) return;
      this.err = ""; this.msg = "";
      try {
        const r = await CorkApi.curveClose({ run_id: this.lv.run_id, curve_code: this.cv.curve_code || "" });
        this.msg = "液位曲线已闭合：" + r.item.curve_code;
        await this.loadGate();
      } catch (e) {
        this.err = e.message;
      }
    },
    async doDensity() {
      if (!this.canWrite) return;
      // 页面侧硬闸：未达线不允许发起（服务端事务闸是最终保证）
      if (!this.recordable) {
        this.err = "浮选液位未达线，禁记密度点：请先上报液位并取得达线证明。";
        return;
      }
      this.err = ""; this.msg = ""; this.busy = true;
      try {
        const r = await CorkApi.densityPoint({
          seal_code: this.dp.seal_code,
          run_id: this.lv.run_id,
          measured_rd: Number(this.dp.measured_rd),
          density_grade: this.dp.density_grade,
          note: this.dp.note,
        });
        this.msg = "正式密度点 " + r.item.seal_code + " 已与达线证明共事务提交入正式册";
        this.dp.seal_code = "";
        await this.reload();
        await this.loadGate();
        await this.loadMirages();
      } catch (e) {
        this.err = e.message;
        await this.loadGate();
        await this.loadMirages();
      } finally {
        this.busy = false;
      }
    },
    redLabel(code) {
      return {
        fake_level_reached: "假达线",
        fake_recordable: "假可记点",
        fake_curve_closed: "假曲线闭合",
      }[code] || code;
    },
  },
  template: `
  <div>
    <div class="panel" :class="recordable ? 'cf-gate-ok' : 'cf-gate-no'">
      <div style="display:flex;align-items:center;gap:.7rem;flex-wrap:wrap">
        <span class="cf-lamp" :class="status && status.lamp_on ? 'cf-lamp-on' : 'cf-lamp-off'"></span>
        <strong style="color:#2a3b32">液位灯：{{ status ? status.lamp_state : '未选择运行' }}</strong>
        <span class="badge" :style="recordable ? 'background:#d4ebe4;color:#1a5248' : 'background:#f6d9d4;color:#a33'">
          {{ recordable ? '可记密度点' : '禁记密度点' }}
        </span>
        <span style="font-size:.85rem;color:#4a5c52;flex:1;min-width:220px">{{ gate ? gate.reason : '请选择浮选运行以读取液位闸口' }}</span>
      </div>
      <div class="cf-bar"><div class="cf-bar-fill" :style="{ width: levelPct + '%', background: recordable ? '#2d8a72' : '#c0564b' }"></div></div>
      <div style="font-size:.82rem;color:#5a6b60;margin-top:.35rem">
        当前液位 {{ status && status.level_mm != null ? status.level_mm : '—' }} mm ／ 达线线位 {{ status ? status.line_mm : '—' }} mm
        ｜ 编号 corkfloat-01 主链路：浮选液位未达线禁记密度点
      </div>
    </div>

    <div class="cols-2">
      <div class="panel">
        <h2>浮选液位 · 达线证明</h2>
        <div class="form-row">
          <label>浮选运行</label>
          <select v-model.number="lv.run_id" @change="selectRun(lv.run_id)" :disabled="!canWrite">
            <option v-for="r in runs" :key="r.id" :value="r.id">{{ r.run_code }}（冲坯 #{{ r.blank_id }} · {{ r.tank_code || ('槽' + r.tank_id) }} · {{ r.status }}）</option>
          </select>
        </div>
        <div class="form-row"><label>实测液位 mm</label><input type="number" v-model.number="lv.level_mm" :disabled="!canWrite" /></div>
        <div class="form-row"><label>达线线位 mm</label><input type="number" v-model.number="lv.line_mm" :disabled="!canWrite" /></div>
        <div class="form-row"><label>来源</label>
          <select v-model="lv.source" :disabled="!canWrite">
            <option value="manual">人工读数（液位灯线下）</option>
            <option value="level_gauge">液位计（需灯态在线）</option>
          </select>
        </div>
        <button class="btn" :disabled="!canWrite || busy || !lv.run_id" @click="doProof">上报液位 · 出具达线证明</button>
        <p style="font-size:.82rem;color:#5a6b60;margin-top:.5rem">未达线将被拒绝且不留证明；假达线由液位服务单独打红。</p>
      </div>

      <div class="panel">
        <h2>液位曲线</h2>
        <svg v-if="curveGeom.has" :viewBox="'0 0 ' + curveGeom.W + ' ' + curveGeom.H" class="cf-curve" preserveAspectRatio="none">
          <line :x1="20" :x2="curveGeom.W - 20" :y1="curveGeom.lineY" :y2="curveGeom.lineY" stroke="#c0564b" stroke-dasharray="5 4" stroke-width="1.5" />
          <polyline :points="curveGeom.points" fill="none" stroke="#1f6b5c" stroke-width="2.2" />
        </svg>
        <p v-else style="font-size:.85rem;color:#7a8a80">暂无液位采样：出具达线证明时会写入第一个点；也可由曲线服务逐点采集后闭合。</p>
        <div class="form-row" style="margin-top:.6rem"><label>曲线号（可留空自动生成）</label><input v-model="cv.curve_code" placeholder="LC-...." :disabled="!canWrite" /></div>
        <button class="btn ghost" :disabled="!canWrite || !lv.run_id" @click="doCloseCurve">按采样闭合曲线</button>
        <span v-if="status && status.curve" class="badge" style="margin-left:.6rem">{{ status.curve.curve_code }} · {{ status.curve.closed ? '已闭合' : '未闭合' }}</span>
      </div>
    </div>

    <div class="panel">
      <h2>密度点 · 入正式册（唯一写路径：证明与点共事务）</h2>
      <p style="font-size:.85rem;color:#5a6b60;margin-bottom:.6rem">
        达线证明与密度点在同一事务提交；未达线/假证明整体回滚，正式册无新点。互斥段：<code>液位密度互斥</code>。
      </p>
      <div class="cols-2">
        <div>
          <div class="form-row"><label>封存号</label><input v-model="dp.seal_code" placeholder="FS-DEN-...." :disabled="!canWrite || !recordable" /></div>
          <div class="form-row"><label>实测密度 rd（kg/m³）</label><input type="number" step="0.1" v-model.number="dp.measured_rd" :disabled="!canWrite || !recordable" /></div>
          <div class="form-row"><label>密度档</label>
            <select v-model="dp.density_grade" :disabled="!canWrite || !recordable">
              <option>轻档</option><option>中档</option><option>重档</option><option>特重</option>
            </select>
          </div>
        </div>
        <div style="display:flex;flex-direction:column;justify-content:flex-end;gap:.5rem">
          <button class="btn" :disabled="!canWrite || !recordable || busy || !dp.seal_code" @click="doDensity">
            {{ recordable ? '记正式密度点（共事务提交）' : '液位未达线 · 禁止记密度点' }}
          </button>
          <p v-if="!recordable" class="err" style="margin:0">闸口判定不可记：{{ gate ? gate.reason : '无液位状态' }}</p>
        </div>
      </div>
    </div>

    <div class="panel">
      <h2>班后三灯巡检（分服务打红）</h2>
      <table class="data" v-if="mirages.length">
        <thead><tr><th>红灯</th><th>责任服务</th><th>凭证</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="(m, i) in mirages" :key="i">
            <td><span class="badge" style="background:#f6d9d4;color:#a33">{{ redLabel(m.light_code) }}</span></td>
            <td>{{ m.service }}</td><td>{{ m.ref_key }}</td><td style="font-size:.82rem">{{ m.message }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else style="font-size:.88rem;color:#1f6b5c">三灯皆绿：未发现假达线 / 假可记点 / 假曲线闭合。</p>
      <button class="btn ghost" style="margin-top:.6rem" @click="loadMirages">重新巡检</button>
    </div>

    <div class="panel">
      <h2>最近封存单</h2>
      <table class="data">
        <thead><tr><th>单号</th><th>运行</th><th>密度</th><th>档</th><th>状态</th><th>操作人</th></tr></thead>
        <tbody>
          <tr v-for="s in seals.slice(0, 12)" :key="s.id">
            <td>{{ s.seal_code }}</td><td>#{{ s.run_id }}</td><td>{{ s.measured_rd }}</td><td>{{ s.density_grade }}</td>
            <td><span class="badge" :style="s.sealed ? 'background:#d4ebe4;color:#1a5248' : ''">{{ s.sealed ? '正式' : '草稿' }}</span></td>
            <td>{{ s.operator }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <p v-if="msg" style="color:#1f6b5c">{{ msg }}</p>
    <p v-if="err" class="err">{{ err }}</p>
  </div>
  `,
};
