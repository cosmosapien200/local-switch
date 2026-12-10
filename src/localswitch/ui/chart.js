// Small canvas charts: TimeChart (lines or points over time) and StackedBars (per-day totals).
// No dependencies; HiDPI aware; colours come from CSS variables so light/dark both work.

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || name;

function niceStep(range, ticks) {
  const raw = range / Math.max(1, ticks);
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const step = norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10;
  return step * mag;
}

function binaryStep(range, ticks) {
  // powers of two (and 1.5x) in the given unit: 0.25, 0.5, 1, 2, 4 …
  const raw = range / Math.max(1, ticks);
  let step = 2 ** Math.ceil(Math.log2(raw));
  if (step * 0.75 >= raw) step *= 0.75;
  return step;
}

function setupCanvas(el) {
  el.classList.add("chart");
  const canvas = document.createElement("canvas");
  const tip = document.createElement("div");
  tip.className = "tip";
  el.append(canvas, tip);
  return { canvas, tip };
}

function fit(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}

const fmtClock = (t, withSec) => {
  const d = new Date(t * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return withSec ? `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}` : `${p(d.getHours())}:${p(d.getMinutes())}`;
};

export class TimeChart {
  /**
   * @param {HTMLElement} el
   * @param {{series: {label:string,color:string}[], fmt?: (v:number)=>string, points?: boolean,
   *          windowS?: number, yMin?: number, yMax?: number}} opts
   */
  constructor(el, opts) {
    this.el = el;
    this.opts = Object.assign({ fmt: (v) => v.toFixed(1), points: false, windowS: null, yMin: 1 }, opts);
    Object.assign(this, setupCanvas(el));
    this.x = [];
    this.ys = this.opts.series.map(() => []);
    this.hoverX = null;
    new ResizeObserver(() => this.draw()).observe(el);
    this.canvas.addEventListener("mousemove", (e) => { this.hoverX = e.offsetX; this.draw(); });
    this.canvas.addEventListener("mouseleave", () => { this.hoverX = null; this.tip.style.display = "none"; this.draw(); });
  }

  setData(x, ys) { this.x = x; this.ys = ys; this.draw(); }

  range() {
    if (this.opts.windowS) {
      const now = Date.now() / 1000;
      return [now - this.opts.windowS, now];
    }
    if (!this.x.length) return [Date.now() / 1000 - 3600, Date.now() / 1000];
    const a = this.x[0], b = this.x[this.x.length - 1];
    return a === b ? [a - 60, b + 60] : [a, b];
  }

  draw() {
    const { ctx, w, h } = fit(this.canvas);
    ctx.clearRect(0, 0, w, h);
    const padL = 48, padR = 10, padT = 8, padB = 20;
    const pw = w - padL - padR, ph = h - padT - padB;
    if (pw <= 10 || ph <= 10) return;
    const [x0, x1] = this.range();
    let ymax = this.opts.yMax ?? 0;
    if (this.opts.yMax == null) {
      for (let s = 0; s < this.ys.length; s++)
        for (let i = 0; i < this.x.length; i++) {
          const v = this.ys[s][i];
          if (v != null && this.x[i] >= x0 && v > ymax) ymax = v;
        }
      ymax = Math.max(this.opts.yMin, ymax * 1.12);
    }
    // byte axes tick on round binary units (…, 256 MB, 512 MB, 1 GB, 2 GB …)
    const unit = this.opts.bytes ? (ymax >= 2 ** 30 ? 2 ** 30 : 2 ** 20) : 1;
    const step = this.opts.bytes ? binaryStep(ymax / unit, 4) * unit : niceStep(ymax, 4);
    ymax = Math.ceil(ymax / step - 1e-9) * step;
    const X = (t) => padL + ((t - x0) / (x1 - x0)) * pw;
    const Y = (v) => padT + ph - (v / ymax) * ph;

    // grid + y labels
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = css("--muted");
    ctx.strokeStyle = css("--line");
    ctx.lineWidth = 1;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let v = 0; v <= ymax + 1e-9; v += step) {
      const y = Math.round(Y(v)) + 0.5;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
      ctx.fillText(this.opts.fmt(v), padL - 6, y);
    }
    // x labels
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const span = x1 - x0;
    // pick the smallest step that keeps labels at least ~64 px apart
    const steps = [10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400, 172800, 604800];
    const xs = steps.find((st) => (st / span) * pw >= 64) || steps[steps.length - 1];
    for (let t = Math.ceil(x0 / xs) * xs; t <= x1; t += xs) {
      ctx.fillText(xs >= 86400 ? new Date(t * 1000).toLocaleDateString() : fmtClock(t, xs < 60), X(t), padT + ph + 5);
    }

    // series
    ctx.save();
    ctx.beginPath(); ctx.rect(padL, padT - 2, pw, ph + 4); ctx.clip();
    this.opts.series.forEach((s, si) => {
      const color = css(s.color);
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1.8;
      const ys = this.ys[si] || [];
      if (this.opts.points) {
        for (let i = 0; i < this.x.length; i++) {
          if (ys[i] == null) continue;
          ctx.beginPath(); ctx.arc(X(this.x[i]), Y(ys[i]), 3, 0, Math.PI * 2); ctx.fill();
        }
      } else {
        ctx.beginPath();
        let pen = false;
        for (let i = 0; i < this.x.length; i++) {
          const v = ys[i];
          const gap = i > 0 && this.x[i] - this.x[i - 1] > 30;
          if (v == null || gap) { pen = false; if (v == null) continue; }
          const px = X(this.x[i]), py = Y(v);
          pen ? ctx.lineTo(px, py) : ctx.moveTo(px, py);
          pen = true;
        }
        ctx.stroke();
      }
    });
    ctx.restore();

    // hover
    if (this.hoverX != null && this.x.length) {
      const t = x0 + ((this.hoverX - padL) / pw) * (x1 - x0);
      let best = -1, bd = Infinity;
      for (let i = 0; i < this.x.length; i++) {
        const d = Math.abs(this.x[i] - t);
        if (d < bd) { bd = d; best = i; }
      }
      if (best >= 0 && Math.abs(X(this.x[best]) - this.hoverX) < 40) {
        const px = X(this.x[best]);
        ctx.strokeStyle = css("--muted");
        ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(px, padT); ctx.lineTo(px, padT + ph); ctx.stroke();
        ctx.setLineDash([]);
        const rows = this.opts.series.map((s, si) => {
          const v = (this.ys[si] || [])[best];
          return v == null ? "" : `<div><i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${css(s.color)};margin-right:5px"></i>${s.label}: <b>${this.opts.fmt(v)}</b></div>`;
        }).join("");
        this.tip.innerHTML = `<div class="muted">${fmtClock(this.x[best], true)}</div>${rows}`;
        this.tip.style.display = "block";
        const tw = this.tip.offsetWidth;
        this.tip.style.left = `${Math.min(w - tw - 4, Math.max(4, px + 10))}px`;
        this.tip.style.top = `${padT}px`;
      } else {
        this.tip.style.display = "none";
      }
    }
  }
}

export class StackedBars {
  /** @param {HTMLElement} el @param {{fmt?: (v:number)=>string}} opts */
  constructor(el, opts = {}) {
    this.el = el;
    this.opts = Object.assign({ fmt: (v) => String(Math.round(v)) }, opts);
    Object.assign(this, setupCanvas(el));
    this.cats = [];
    this.series = [];
    this.hover = null;
    new ResizeObserver(() => this.draw()).observe(el);
    this.canvas.addEventListener("mousemove", (e) => { this.hover = e.offsetX; this.draw(); });
    this.canvas.addEventListener("mouseleave", () => { this.hover = null; this.tip.style.display = "none"; this.draw(); });
  }

  /** @param {string[]} cats @param {{label:string,color:string,values:number[]}[]} series */
  setData(cats, series) { this.cats = cats; this.series = series; this.draw(); }

  draw() {
    const { ctx, w, h } = fit(this.canvas);
    ctx.clearRect(0, 0, w, h);
    const padL = 56, padR = 10, padT = 8, padB = 22;
    const pw = w - padL - padR, ph = h - padT - padB;
    if (pw <= 10 || ph <= 10 || !this.cats.length) return;
    const totals = this.cats.map((_, i) => this.series.reduce((a, s) => a + (s.values[i] || 0), 0));
    let ymax = Math.max(1, ...totals) * 1.1;
    const step = niceStep(ymax, 4);
    ymax = Math.ceil(ymax / step) * step;
    const Y = (v) => padT + ph - (v / ymax) * ph;
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = css("--muted");
    ctx.strokeStyle = css("--line");
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let v = 0; v <= ymax + 1e-9; v += step) {
      const y = Math.round(Y(v)) + 0.5;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
      ctx.fillText(this.opts.fmt(v), padL - 6, y);
    }
    const bw = pw / this.cats.length;
    const barW = Math.max(2, Math.min(36, bw * 0.7));
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const every = Math.ceil(this.cats.length / Math.max(1, Math.floor(pw / 70)));
    let hoverIdx = this.hover == null ? -1 : Math.floor((this.hover - padL) / bw);
    if (hoverIdx < 0 || hoverIdx >= this.cats.length) hoverIdx = -1;
    this.cats.forEach((c, i) => {
      const cx = padL + bw * i + bw / 2;
      let acc = 0;
      this.series.forEach((s) => {
        const v = s.values[i] || 0;
        if (!v) return;
        ctx.fillStyle = css(s.color);
        ctx.globalAlpha = hoverIdx === -1 || hoverIdx === i ? 1 : 0.55;
        ctx.fillRect(cx - barW / 2, Y(acc + v), barW, Y(acc) - Y(acc + v));
        acc += v;
      });
      ctx.globalAlpha = 1;
      if (i % every === 0) { ctx.fillStyle = css("--muted"); ctx.fillText(c.slice(5), cx, padT + ph + 5); }
    });
    if (hoverIdx >= 0) {
      const rows = this.series.filter((s) => s.values[hoverIdx]).map((s) =>
        `<div><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${css(s.color)};margin-right:5px"></i>${s.label}: <b>${this.opts.fmt(s.values[hoverIdx])}</b></div>`).join("");
      this.tip.innerHTML = `<div class="muted">${this.cats[hoverIdx]}</div>${rows || "<div>nothing</div>"}`;
      this.tip.style.display = "block";
      const cx = padL + bw * hoverIdx + bw / 2;
      this.tip.style.left = `${Math.min(w - this.tip.offsetWidth - 4, Math.max(4, cx + 12))}px`;
      this.tip.style.top = `${padT}px`;
    } else {
      this.tip.style.display = "none";
    }
  }
}
