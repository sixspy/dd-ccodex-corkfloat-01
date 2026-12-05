const ViewFloatSeal = {
  props: ["canWrite"],
  data() {
    return {
      blanks: [],
      tanks: [],
      seals: [],
      gate: null,
      err: "",
      msg: "",
      fl: { run_code: "", blank_id: null, tank_id: 1 },
      sd: { seal_code: "", run_id: 0, measured_rd: 230, density_grade: "中档" },
    };
  },
  watch: {
    "sd.run_id"() {
      this.loadGate();
    },
  },
  async mounted() {
    await this.reload();
  },
  methods: {
    async reload() {
      try {
        const [b, t, s] = await Promise.all([
          CorkApi.blanks(),
          CorkApi.tanks(),
          CorkApi.json("/api/float/seals"),
        ]);
        this.blanks = (b.items || []).filter((x) => !x.float_sealed);
        this.tanks = t.items || [];
        this.seals = s.items || [];
        if (!this.fl.blank_id && this.blanks.length) this.fl.blank_id = this.blanks[0].id;
        if (this.tanks.length) this.fl.tank_id = this.tanks[0].id;
        if (this.sd.run_id) await this.loadGate();
        this.err = "";
      } catch (e) {
        this.err = e.message;
      }
    },
    async loadGate() {
      if (!this.sd.run_id) { this.gate = null; return; }
      try {
        const r = await CorkApi.levelStatus(this.sd.run_id);
        this.gate = r.data && r.data.gate ? r.data.gate : null;
      } catch (_) {
        this.gate = null;
      }
    },
    gateBlocks(runId) {
      // 仅当当前查看运行的闸口明确不可记时，禁用该行的正式封存；
      // 服务端事务闸是最终保证（未达线返回 400）。
      if (!this.gate) return false;
      if (Number(runId) !== Number(this.sd.run_id)) return false;
      return this.gate.recordable === false;
    },
    async doFloat() {
      if (!this.canWrite) return;
      try {
        const r = await CorkApi.floatRun(this.fl);
        this.sd.run_id = r.item?.id || r.id || this.sd.run_id;
        this.msg = "浮选运行已开";
        await this.reload();
      } catch (e) {
        this.err = e.message;
      }
    },
    async doSeal() {
      if (!this.canWrite) return;
      try {
        await CorkApi.sealDraft(this.sd);
        this.msg = "密度封存草稿已记（草稿非正式册，正式封存须过液位闸）";
        await this.reload();
      } catch (e) {
        this.err = e.message;
      }
    },
    async finalize(sealId) {
      if (!this.canWrite) return;
      try {
        await CorkApi.sealFinal(sealId);
        this.msg = "密度已凭液位达线证明正式封存";
        await this.reload();
      } catch (e) {
        this.err = e.message;
        await this.loadGate();
      }
    },
  },
  template: `
  <div>
    <div class="panel" :class="gate && gate.recordable ? 'cf-gate-ok' : 'cf-gate-no'">
      <h2 style="margin-bottom:.4rem">液位闸 · 密度入册前置</h2>
      <div v-if="!sd.run_id" style="font-size:.86rem;color:#5a6b60">
        先在下方选择/开启浮选运行（或在「浮选液位」页上报液位取得达线证明）。
      </div>
      <div v-else style="display:flex;align-items:center;gap:.7rem;flex-wrap:wrap">
        <span class="cf-lamp" :class="gate && gate.recordable ? 'cf-lamp-on' : 'cf-lamp-off'"></span>
        <span class="badge" :style="gate && gate.recordable ? 'background:#d4ebe4;color:#1a5248' : 'background:#f6d9d4;color:#a33'">
          {{ gate && gate.recordable ? '液位达线 · 可正式封存' : '液位未达线 · 禁止正式封存' }}
        </span>
        <span style="font-size:.84rem;color:#4a5c52;flex:1;min-width:220px">{{ gate ? gate.reason : '闸口状态加载中…' }}</span>
      </div>
      <p style="font-size:.82rem;color:#5a6b60;margin-top:.4rem">
        corkfloat-01：浮选液位未达线禁记密度点；正式封存走「液位密度互斥」段共事务，未达线回滚无新点。
        液位与曲线操作请前往「浮选液位」页。
      </p>
    </div>

    <div class="cols-2">
      <div class="panel">
        <h2>浮选槽</h2>
        <table class="data">
          <thead><tr><th>槽号</th><th>目标密度</th><th>达线线位</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="t in tanks" :key="t.id">
              <td>{{t.tank_code}}</td><td>{{t.target_density}}</td><td>{{t.level_line_mm ?? '—'}} mm</td>
              <td><span class="badge">{{t.status}}</span></td>
            </tr>
          </tbody>
        </table>
        <div class="form-row" style="margin-top:.8rem"><label>运行号</label><input v-model="fl.run_code" :disabled="!canWrite" /></div>
        <div class="form-row"><label>冲坯 id</label><input type="number" v-model.number="fl.blank_id" :disabled="!canWrite" /></div>
        <div class="form-row"><label>槽 id</label><input type="number" v-model.number="fl.tank_id" :disabled="!canWrite" /></div>
        <button class="btn" :disabled="!canWrite" @click="doFloat">开浮选</button>
      </div>
      <div class="panel">
        <h2>密度封存（密度页）</h2>
        <p style="font-size:.85rem;color:#5a6b60;margin-bottom:.6rem">草稿可先记；点「正式封存」时服务端校验该运行的液位达线证明，未达线一律 400 回滚。</p>
        <div class="form-row"><label>封存号</label><input v-model="sd.seal_code" :disabled="!canWrite" placeholder="FS-...." /></div>
        <div class="form-row"><label>运行 id</label><input type="number" v-model.number="sd.run_id" :disabled="!canWrite" /></div>
        <div class="form-row"><label>实测密度</label><input type="number" v-model.number="sd.measured_rd" :disabled="!canWrite" /></div>
        <div class="form-row"><label>密度档</label><input v-model="sd.density_grade" :disabled="!canWrite" /></div>
        <button class="btn ghost" :disabled="!canWrite" @click="doSeal">记封存草稿</button>
      </div>
    </div>
    <div class="panel">
      <h2>封存单</h2>
      <table class="data">
        <thead><tr><th>单号</th><th>运行</th><th>密度</th><th>档</th><th>状态</th><th></th></tr></thead>
        <tbody>
          <tr v-for="s in seals" :key="s.id">
            <td>{{s.seal_code}}</td><td>#{{s.run_id}}</td><td>{{s.measured_rd}}</td><td>{{s.density_grade}}</td>
            <td>{{s.sealed ? '已正式封存' : '草稿'}}</td>
            <td>
              <button v-if="!s.sealed" class="btn"
                      :disabled="!canWrite || gateBlocks(s.run_id)"
                      :title="gateBlocks(s.run_id) ? '液位未达线，禁止正式封存' : ''"
                      @click="finalize(s.id)">正式封存</button>
              <span v-else class="badge">完成</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-if="msg" style="color:#1f6b5c">{{msg}}</p>
    <p v-if="err" class="err">{{err}}</p>
  </div>
  `,
};
