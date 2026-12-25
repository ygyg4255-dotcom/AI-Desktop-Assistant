/* Ultron 3D core: glass sphere, spinning triangle emblem and inclined orbital rings.
 *
 * One scene, two renderers with the same five primitives (ribbon, tri, dot, body, glass): WebGL, or a plain
 * 2D canvas when WebGL is missing, software-only or lost. Primitives are drawn back to front, so the far half
 * of every ring goes behind the sphere and the near half in front of it.
 * Driven by window.UltronCore.setState(name) and setLevel(microphone RMS). */
(function () {
  'use strict';
  const stage = document.getElementById('core-stage');
  if (!stage) return;
  let canvas = document.getElementById('core-canvas');
  const baseCanvas = document.getElementById('core-base');
  const waveCanvas = document.getElementById('wave-canvas');

  // Scene units: every canvas is scaled to fit (CSS object-fit keeps the proportions).
  const W = 480, H = 350, CX = 240, CY = 150, R = 104, FOCAL = 5.5, TAU = Math.PI * 2;
  const WAVE_W = 480, WAVE_H = 56, BARS = 79;

  // spin = speed factor, glow = brightness, wave = resting waveform height. 30-60 FPS while visible.
  const PRESETS = {
    idle:      { spin: 0.55, glow: 0.75, wave: 0.10, fps: 30 },
    listening: { spin: 1.00, glow: 1.00, wave: 0.22, fps: 60 },
    thinking:  { spin: 2.40, glow: 0.95, wave: 0.30, fps: 60 },
    speaking:  { spin: 1.20, glow: 1.15, wave: 0.85, fps: 60 },
    offline:   { spin: 0,    glow: 0.22, wave: 0,    fps: 30 },
  };
  // r = radius and y = height in sphere radii; tilt/roll = inclination; speed = signed turn rate.
  const RINGS = [
    { r: 1.95, y: 0.02, tilt: 0.24, roll: -0.17, speed: 0.55, width: 3.6, alpha: 1.25, arcs: 1 },
    { r: 1.80, y: 0.02, tilt: 0.27, roll: -0.21, speed: -0.38, width: 1.4, alpha: 1.00, arcs: 2 },
    { r: 1.32, y: 0.00, tilt: 1.05, roll: 0.62, speed: 0.95, width: 1.5, alpha: 0.85, arcs: 3 },
    { r: 1.62, y: 0.66, tilt: 0.33, roll: 0.05, speed: -0.70, width: 3.0, alpha: 1.20, arcs: 1 },
    { r: 1.88, y: 0.62, tilt: 0.30, roll: -0.03, speed: 0.30, width: 1.2, alpha: 0.75, arcs: 2 },
  ];
  const RED = [1, 0.13, 0.19];

  // ---- 3D helpers -------------------------------------------------------------------------
  function rotate(p, ax, ay, az) {
    let [x, y, z] = p, c = Math.cos(ay), s = Math.sin(ay);
    [x, z] = [x * c + z * s, z * c - x * s];
    c = Math.cos(ax); s = Math.sin(ax);
    [y, z] = [y * c - z * s, y * s + z * c];
    c = Math.cos(az); s = Math.sin(az);
    return [x * c - y * s, x * s + y * c, z];
  }
  function project(p) {  // +z points at the viewer
    const k = FOCAL / (FOCAL - p[2]);
    return [CX + p[0] * R * k, CY + p[1] * R * k, k];
  }

  // Points spread evenly over the sphere (golden spiral), at slightly different depths.
  const DUST = Array.from({ length: 110 }, function (_, i) {
    const y = 1 - (i + 0.5) / 55, ring = Math.sqrt(1 - y * y), a = i * 2.39996, d = 0.72 + 0.26 * ((i * 7) % 10) / 10;
    return [Math.cos(a) * ring * d, y * d, Math.sin(a) * ring * d];
  });

  // Emblem: a bevelled, hollow, downward triangle plus a small chevron, as flat quads.
  const EMBLEM = (function () {
    const tri = (k, z, dy) => [[-0.56, -0.40], [0.56, -0.40], [0, 0.50]]
      .map((v) => [v[0] * k, (v[1] + 0.1) * k - 0.1 + (dy || 0), z]);
    const faces = [];
    for (const side of [1, -1]) {
      const outer = tri(1, 0.05 * side), ridge = tri(0.74, 0.16 * side), inner = tri(0.42, 0.03 * side);
      const mark = tri(0.26, 0.10 * side, -0.05);
      for (let i = 0; i < 3; i++) {
        const j = (i + 1) % 3;
        faces.push({ q: [outer[i], outer[j], ridge[j], ridge[i]], rim: side }, { q: [ridge[i], ridge[j], inner[j], inner[i]] });
      }
      faces.push({ q: [mark[0], mark[1], mark[2], mark[2]] });
    }
    const front = tri(1, 0.05), back = tri(1, -0.05);
    for (let i = 0; i < 3; i++) faces.push({ q: [front[i], front[(i + 1) % 3], back[(i + 1) % 3], back[i]] });
    return faces;
  })();

  // ---- WebGL renderer: the whole frame is one buffer and one draw call --------------------
  const VERT = 'attribute vec2 p; attribute vec3 q; attribute vec4 c; varying vec3 v; varying vec4 k;' +
    'void main(){ v=q; k=c; gl_Position=vec4(p.x/' + (W / 2) + '.-1., 1.-p.y/' + (H / 2) + '.,0,1); }';
  // q.z picks the primitive: 0 flat triangle, 1 ribbon, 2 dot, 3 dark sphere body, 4 glass shell.
  const FRAG = `precision mediump float; varying vec3 v; varying vec4 k; uniform float t;
    float hash(vec3 p){ return fract(sin(dot(p, vec3(12.99, 78.23, 37.72))) * 4375.85); }
    float noise(vec3 p){ vec3 i=floor(p), f=fract(p); f=f*f*(3.-2.*f);
      return mix(mix(mix(hash(i),hash(i+vec3(1,0,0)),f.x),mix(hash(i+vec3(0,1,0)),hash(i+vec3(1,1,0)),f.x),f.y),
        mix(mix(hash(i+vec3(0,0,1)),hash(i+vec3(1,0,1)),f.x),mix(hash(i+vec3(0,1,1)),hash(i+vec3(1,1,1)),f.x),f.y),f.z); }
    vec4 light(vec3 c){ return vec4(c, clamp(max(c.r, max(c.g, c.b)), 0., 1.)); }
    void main(){
      if (v.z < .5) { gl_FragColor = vec4(k.rgb * k.a, k.a); return; }
      if (v.z < 1.5) { float d = min(1., abs(v.x)), core = 1. - smoothstep(v.y * .5, v.y, d), halo = pow(1. - d, 2.6) * .75;
        gl_FragColor = light(min(vec3(1), k.rgb * (halo + core) + vec3(0, .30, .32) * core * k.a) * k.a); return; }
      float d2 = dot(v.xy, v.xy);
      if (v.z < 2.5) { float g = max(0., 1. - sqrt(d2)); gl_FragColor = light(min(vec3(1), k.rgb * g * g + vec3(g * g * g * g * g) * k.a) * k.a); return; }
      if (v.z < 3.5) { float a = (1. - smoothstep(.96, 1., d2)) * .80; gl_FragColor = vec4(vec3(.035, .004, .016) * a, a); return; }
      float d = sqrt(d2);
      if (d > 1.) { float o = max(0., 1. - (d - 1.) * 5.); gl_FragColor = light(vec3(.75, .10, .22) * o * o * o * .55 * k.a); return; }
      float z = sqrt(1. - d2), rim = pow(1. - z, 2.6);
      vec3 cool = vec3(.50, .42, 1.), warm = vec3(1., .16, .28);
      vec3 col = mix(cool, warm, smoothstep(-.7, .75, v.y)) * rim * 1.15 + vec3(.9, .8, 1.) * smoothstep(.955, .99, d) * .55;
      float c = cos(t * .25), s = sin(t * .25); vec3 n = vec3(v.x * c + z * s, v.y, z * c - v.x * s);
      float vein = 1. - abs(noise(n * 3.4) + .5 * noise(n * 7. + 3.) - .75) * 7.;
      col += vec3(1., .12, .20) * max(0., vein) * (.16 + .30 * rim);
      float hl = smoothstep(.80, .92, d) * (1. - smoothstep(.93, .97, d)) * smoothstep(.55, .95, dot(normalize(v.xy + .0001), normalize(vec2(-.75, -.62))));
      float hr = smoothstep(.84, .93, d) * (1. - smoothstep(.93, .97, d)) * smoothstep(.75, .97, dot(normalize(v.xy + .0001), normalize(vec2(.80, -.55))));
      col += vec3(.45, .62, 1.) * (hl * .75 + hr * .55);
      col *= 1. - .7 * smoothstep(.985, 1., d);  // soft edge into the outer glow
      gl_FragColor = light(min(vec3(1), col * k.a));
    }`;

  function glRenderer(cv) {
    // failIfMajorPerformanceCaveat: a software GL is slower than the 2D canvas, so take the fallback instead.
    const gl = cv.getContext('webgl', { alpha: true, antialias: true, depth: false, powerPreference: 'low-power',
                                        failIfMajorPerformanceCaveat: true });
    if (!gl) return null;
    const prog = gl.createProgram();
    for (const [type, src] of [[gl.VERTEX_SHADER, VERT], [gl.FRAGMENT_SHADER, FRAG]]) {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src); gl.compileShader(sh); gl.attachShader(prog, sh);
    }
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      console.warn('Ultron core: shader rejected, using the 2D canvas.', gl.getProgramInfoLog(prog));
      return null;
    }
    gl.useProgram(prog);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    let offset = 0;
    for (const [name, size] of [['p', 2], ['q', 3], ['c', 4]]) {
      const loc = gl.getAttribLocation(prog, name);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, size, gl.FLOAT, false, 36, offset);
      offset += size * 4;
    }
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);  // colours are premultiplied
    const time = gl.getUniformLocation(prog, 't');
    let buf = [];
    const vert = (x, y, u, v, kind, c, a) => buf.push(x, y, u, v, kind, c[0], c[1], c[2], a);
    function quad(x, y, r, reach, kind, c, a) {
      const e = r * reach;
      for (const [u, v] of [[-1, -1], [1, -1], [1, 1], [-1, -1], [1, 1], [-1, 1]]) vert(x + u * e, y + v * e, u * reach, v * reach, kind, c, a);
    }
    return {
      name: 'webgl',
      begin: function () { buf = []; },
      ribbon: function (a, b, c) {  // points are [x, y, nx, ny, width, alpha]
        const side = (p, s) => { const w = p[4] * 0.5 + 7; vert(p[0] + p[2] * w * s, p[1] + p[3] * w * s, s, p[4] * 0.5 / w + 0.05, 1, c, p[5]); };
        side(a, -1); side(a, 1); side(b, 1); side(a, -1); side(b, 1); side(b, -1);
      },
      tri: function (a, b, d, c, alpha) { for (const p of [a, b, d]) vert(p[0], p[1], 0, 0, 0, c, alpha); },
      dot: function (x, y, r, c, a) { quad(x, y, r, 1, 2, c, a); },
      body: function (x, y, r) { quad(x, y, r, 1, 3, RED, 1); },
      glass: function (x, y, r, a) { quad(x, y, r, 1.2, 4, RED, a); },
      end: function (t) {
        gl.viewport(0, 0, cv.width, cv.height);
        gl.clear(gl.COLOR_BUFFER_BIT);
        gl.uniform1f(time, t % 1000);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(buf), gl.DYNAMIC_DRAW);
        gl.drawArrays(gl.TRIANGLES, 0, buf.length / 9);
      },
    };
  }

  // ---- 2D fallback ------------------------------------------------------------------------
  function rgba(c, a) { return 'rgba(' + c.map((v) => Math.round(Math.min(1, v) * 255)).join(',') + ',' + Math.max(0, Math.min(1, a)).toFixed(3) + ')'; }

  function canvasRenderer(cv) {
    const ctx = cv.getContext('2d');
    if (!ctx) return null;
    function radial(x, y, r, stops) {
      const g = ctx.createRadialGradient(x, y, 0, x, y, r);
      for (const [at, colour] of stops) g.addColorStop(at, colour);
      ctx.fillStyle = g; ctx.beginPath(); ctx.arc(x, y, r, 0, TAU); ctx.fill();
    }
    return {
      name: '2d',
      begin: function () {
        ctx.setTransform(cv.width / W, 0, 0, cv.height / H, 0, 0);
        ctx.clearRect(0, 0, W, H);
        ctx.globalCompositeOperation = 'lighter';
      },
      ribbon: function (a, b, c) {
        const w = (a[4] + b[4]) / 2, al = (a[5] + b[5]) / 2;
        ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]);
        ctx.strokeStyle = rgba(c, al * 0.22); ctx.lineWidth = w + 6; ctx.stroke();
        ctx.strokeStyle = rgba([1, 0.45, 0.48], al); ctx.lineWidth = w; ctx.stroke();
      },
      tri: function (a, b, d, c, alpha) {
        ctx.globalCompositeOperation = 'source-over';
        ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.lineTo(d[0], d[1]); ctx.closePath();
        ctx.fillStyle = ctx.strokeStyle = rgba(c, alpha); ctx.lineWidth = 0.6;
        ctx.fill(); ctx.stroke();  // the stroke hides the seam between two triangles of one face
        ctx.globalCompositeOperation = 'lighter';
      },
      dot: function (x, y, r, c, a) {
        if (r < 3) { ctx.fillStyle = rgba(c, a * 0.8); ctx.fillRect(x - r * 0.35, y - r * 0.35, r * 0.7, r * 0.7); return; }
        radial(x, y, r, [[0, rgba(a > 0.5 ? [1, 0.8, 0.8] : c, a)], [0.25, rgba(c, a * 0.5)], [1, rgba(c, 0)]]);
      },
      body: function (x, y, r) {
        ctx.globalCompositeOperation = 'source-over';
        radial(x, y, r, [[0, 'rgba(12,2,6,.8)'], [1, 'rgba(9,1,5,.8)']]);
        ctx.globalCompositeOperation = 'lighter';
      },
      glass: function (x, y, r, a) {
        radial(x, y, r, [[0, rgba(RED, 0)], [0.7, rgba([0.6, 0.12, 0.35], 0.10 * a)], [0.94, rgba([0.75, 0.3, 0.75], 0.42 * a)], [1, rgba([1, 0.7, 0.9], 0.85 * a)]]);
        ctx.lineWidth = 3; ctx.strokeStyle = rgba([0.4, 0.55, 1], 0.5 * a);
        ctx.beginPath(); ctx.arc(x, y, r * 0.93, 3.45, 4.35); ctx.stroke();
        ctx.beginPath(); ctx.arc(x, y, r * 0.93, 5.35, 5.95); ctx.stroke();
      },
      end: function () {},
    };
  }

  // ---- Scene ------------------------------------------------------------------------------
  let target = PRESETS.idle, stateName = 'idle';
  const cur = Object.assign({}, PRESETS.idle);
  let phase = 0, level = 0, levelTarget = 0;

  function ringPoints(ring) {
    const N = 84, pts = [];
    const tilt = ring.tilt + 0.03 * Math.sin(phase * 0.31 + ring.r * 9), roll = ring.roll + 0.05 * Math.sin(phase * 0.23 + ring.r * 5);
    for (let i = 0; i <= N; i++) {
      const a = (i / N) * TAU;
      const p = rotate([Math.cos(a) * ring.r, 0, Math.sin(a) * ring.r], tilt, 0, roll);
      p[1] += ring.y;
      const s = project(p);
      // Comet-like arcs travelling along the ring are what makes its rotation visible.
      let tail = ((a - phase * ring.speed) / TAU * ring.arcs) % 1;
      if (tail < 0) tail += 1;
      if (ring.speed < 0) tail = 1 - tail;
      const depth = 0.5 + 0.5 * p[2] / ring.r;  // 0 far .. 1 near
      pts.push({ s: s, z: p[2], w: ring.width * (0.6 + 0.6 * depth) * s[2],
                 a: ring.alpha * (0.34 + 0.66 * Math.pow(tail, 1.8)) * (0.42 + 0.58 * depth) * cur.glow });
    }
    return pts.map(function (q, i) {
      const a = pts[i ? i - 1 : N - 1].s, b = pts[i < N ? i + 1 : 1].s;  // the last point repeats the first
      const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1;
      return { v: [q.s[0], q.s[1], -dy / len, dx / len, q.w, Math.min(1, q.a)], z: q.z };
    });
  }

  function drawRings(r, rings, front) {
    for (const pts of rings) {
      for (let i = 1; i < pts.length; i++) {
        if ((pts[i - 1].z + pts[i].z > 0) === front) r.ribbon(pts[i - 1].v, pts[i].v, RED);
      }
    }
  }

  function drawEmblem(r) {
    const spin = phase * 0.62, yaw = spin - 0.40 * Math.sin(2 * spin);  // lingers while it faces the viewer
    const pitch = 0.20 * Math.sin(phase * 0.45);
    const faces = EMBLEM.map(function (f) {
      const q = f.q.map((p) => { const v = rotate([p[0], p[1] + 0.02, p[2]], pitch, yaw, 0); v[1] -= 0.06; return v; });
      const [a, b, c] = q;
      const u = [b[0] - a[0], b[1] - a[1], b[2] - a[2]], w = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
      let n = [u[1] * w[2] - u[2] * w[1], u[2] * w[0] - u[0] * w[2], u[0] * w[1] - u[1] * w[0]];
      const len = (Math.hypot(n[0], n[1], n[2]) || 1) * (n[2] < 0 ? -1 : 1);  // always lit from the visible side
      n = n.map((v) => v / len);
      return { rim: f.rim * Math.cos(yaw) > 0, q: q, z: (q[0][2] + q[1][2] + q[2][2] + q[3][2]) / 4, lit: Math.max(0, -0.42 * n[0] - 0.66 * n[1] + 0.62 * n[2]) };
    }).sort((a, b) => a.z - b.z);
    for (const f of faces) {
      const l = f.lit, shine = Math.pow(l, 12), g = 0.55 + 0.45 * Math.min(1, cur.glow);
      const c = [Math.min(1, 0.20 + 0.95 * l) * g, (0.01 + 0.07 * l + 0.26 * shine) * g, (0.02 + 0.10 * l + 0.24 * shine) * g];
      const s = f.q.map(project);
      r.tri(s[0], s[1], s[2], c, 1);
      r.tri(s[0], s[2], s[3], c, 1);
      if (f.rim) {  // bright outer edge, only on the side facing the viewer
        const dx = s[1][0] - s[0][0], dy = s[1][1] - s[0][1], len = Math.hypot(dx, dy) || 1;
        const end = (p) => [p[0], p[1], -dy / len, dx / len, 0.8, 0.45 * g];
        r.ribbon(end(s[0]), end(s[1]), [1, 0.3, 0.36]);
      }
    }
  }

  function drawScene(r, t) {
    const g = cur.glow, pulse = 1 + 0.06 * Math.sin(t * 2.1) + level * 0.5, rings = RINGS.map(ringPoints);
    r.begin();
    r.dot(CX, CY, R * 2.1, RED, 0.20 * g * pulse);
    r.ribbon([CX, 0, 1, 0, 1, 0.1 * g], [CX, CY - R, 1, 0, 2.2, 0.95 * g], RED);
    drawRings(r, rings, false);
    r.body(CX, CY, R);
    const dust = DUST.map((p) => rotate(p, 0.2, phase * 0.35, 0));
    const speck = (p) => { const s = project(p); r.dot(s[0], s[1], 1.6 + p[2] * 0.7, [1, 0.45, 0.5], (0.45 + 0.45 * p[2]) * g); };
    dust.filter((p) => p[2] < 0).forEach(speck);
    r.dot(CX, CY - 4, R * 0.95, RED, 0.30 * g * pulse);
    drawEmblem(r);
    dust.filter((p) => p[2] >= 0).forEach(speck);
    r.glass(CX, CY, R, Math.min(1.2, g * pulse));
    r.dot(CX, CY - R, 26, RED, 0.9 * g);
    r.dot(CX, CY + R, 46, RED, Math.min(1, 1.0 * g * pulse));
    r.dot(CX, CY + R, 17, RED, Math.min(1, 1.1 * g));
    drawRings(r, rings, true);
    r.end(t);
  }

  // Pedestal and dial never move: painted once per resize on the canvas behind the 3D one.
  function drawBase() {
    const ctx = baseCanvas.getContext('2d');
    ctx.setTransform(baseCanvas.width / W, 0, 0, baseCanvas.height / H, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.strokeStyle = 'rgba(255,90,100,.28)'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.arc(CX, CY, R * 1.42, 0, TAU); ctx.stroke();
    for (let i = 0; i < 120; i++) {
      const a = (i / 120) * TAU, c = Math.cos(a), s = Math.sin(a), len = i % 5 ? 4 : 8;
      ctx.strokeStyle = 'rgba(255,120,125,' + (i % 5 ? 0.22 : 0.42) + ')';
      ctx.beginPath(); ctx.moveTo(CX + c * R * 1.34, CY + s * R * 1.34); ctx.lineTo(CX + c * (R * 1.34 - len), CY + s * (R * 1.34 - len)); ctx.stroke();
    }
    ctx.lineWidth = 1.6; ctx.strokeStyle = 'rgba(255,50,65,.75)';
    for (const [a, b] of [[3.50, 3.97], [5.45, 5.92]]) { ctx.beginPath(); ctx.arc(CX, CY + 8, R * 1.98, a, b); ctx.stroke(); }
    // Discs from the widest (bottom) to the top plate: [half width, top y, thickness]
    for (const [w, y, h] of [[226, 304, 13], [172, 288, 15], [146, 275, 12], [118, 262, 11]]) {
      const ry = w * 0.135, side = ctx.createLinearGradient(CX - w, 0, CX + w, 0);
      for (const [at, c] of [[0, '#0a0c16'], [0.16, '#2b3048'], [0.34, '#0b0b13'], [0.66, '#0b0b13'], [0.84, '#2b3048'], [1, '#0a0c16']]) side.addColorStop(at, c);
      ctx.fillStyle = side;
      ctx.beginPath(); ctx.ellipse(CX, y + h, w, ry, 0, 0, Math.PI); ctx.lineTo(CX - w, y); ctx.lineTo(CX + w, y); ctx.lineTo(CX + w, y + h); ctx.fill();
      const top = ctx.createRadialGradient(CX, y, 4, CX, y, w);
      top.addColorStop(0, 'rgba(150,16,30,1)'); top.addColorStop(0.55, 'rgba(38,6,14,1)'); top.addColorStop(1, 'rgba(13,10,18,1)');
      ctx.fillStyle = top;
      ctx.beginPath(); ctx.ellipse(CX, y, w, ry, 0, 0, TAU); ctx.fill();
      ctx.lineWidth = 1.4; ctx.strokeStyle = 'rgba(255,60,75,.8)'; ctx.stroke();
      ctx.lineWidth = 0.8; ctx.strokeStyle = 'rgba(255,80,90,.35)';
      ctx.beginPath(); ctx.ellipse(CX, y, w * 0.82, ry * 0.82, 0, 0, TAU); ctx.stroke();
    }
    const plate = ctx.createRadialGradient(CX, 311, 10, CX, 311, 130);  // keeps the title readable on the discs
    plate.addColorStop(0, 'rgba(4,2,6,.94)'); plate.addColorStop(0.7, 'rgba(4,2,6,.80)'); plate.addColorStop(1, 'rgba(4,2,6,0)');
    ctx.fillStyle = plate; ctx.fillRect(CX - 130, 288, 260, 50);
  }

  // Waveform: real microphone level; the speaking motion is generated, TTS loudness is not measured.
  function drawWave(t) {
    const ctx = waveCanvas.getContext('2d');
    ctx.setTransform(waveCanvas.width / WAVE_W, 0, 0, waveCanvas.height / WAVE_H, 0, 0);
    ctx.clearRect(0, 0, WAVE_W, WAVE_H);
    const step = WAVE_W / BARS, mid = WAVE_H / 2;
    for (let i = 0; i < BARS; i++) {
      const x = i / (BARS - 1) * 2 - 1;  // -1 .. 1
      const shape = 0.30 + 0.70 * Math.exp(-Math.pow(x / 0.05, 2)) + 0.75 * Math.exp(-Math.pow((Math.abs(x) - 0.58) / 0.07, 2));
      const wobble = 0.5 + 0.28 * Math.sin(t * 7.3 + i * 0.9) + 0.22 * Math.sin(t * 11.1 - i * 1.7);
      const h = Math.max(1.5, (WAVE_H - 4) * Math.min(1, (cur.wave + level * 1.6) * (0.25 + wobble) * shape) * (1 - 0.55 * x * x));
      ctx.fillStyle = 'rgba(255,30,48,.22)'; ctx.fillRect(i * step, mid - h / 2 - 1, step, h + 2);
      ctx.fillStyle = 'rgba(255,72,84,' + (0.55 + 0.45 * Math.min(1, cur.glow)) + ')'; ctx.fillRect(i * step + step * 0.28, mid - h / 2, step * 0.44, h);
    }
  }

  // ---- Loop: 30-60 FPS while visible, stopped while hidden, still with reduced motion -----
  const still = window.matchMedia('(prefers-reduced-motion: reduce)');
  let renderer = null, quality = 0, raf = 0, last = 0, due = 0, slow = 0, frames = 0;

  function resize() {
    const dpr = quality ? 1 : Math.min(window.devicePixelRatio || 1, 2);
    for (const [cv, w, h] of [[canvas, W, H], [baseCanvas, W, H], [waveCanvas, WAVE_W, WAVE_H]]) {
      const scale = Math.max(0.5, Math.min(cv.clientWidth / w, cv.clientHeight / h) || 1) * dpr;
      cv.width = Math.round(w * scale); cv.height = Math.round(h * scale);
    }
    stage.style.setProperty('--unit', `${Math.min(canvas.clientWidth / W, canvas.clientHeight / H)}px`);  // keeps the label on the pedestal
    drawBase();
    paint(performance.now());
  }

  function paint(ts) {
    drawScene(renderer, ts / 1000);
    drawWave(ts / 1000);
  }

  function frame(ts) {
    raf = requestAnimationFrame(frame);
    if (ts < due - 4) return;
    const budget = 1000 / (quality > 1 ? 30 : target.fps), gap = ts - last;
    due = Math.max(due + budget, ts);  // carries the remainder: a 48 Hz screen still averages 30 FPS, not 24
    const dt = Math.min(gap / 1000, 0.1), ease = 1 - Math.exp(-dt * 4);
    last = ts;
    for (const key of ['spin', 'glow', 'wave']) cur[key] += (target[key] - cur[key]) * ease;
    level += (levelTarget - level) * (1 - Math.exp(-dt * 14));
    phase += cur.spin * dt;
    paint(ts);
    // A GPU that misses its budget for most of ~90 frames first loses the extra pixels, then drops to 30 FPS.
    if (gap > budget * 1.5) slow++;
    if (++frames >= 90) {
      if (slow > 45 && quality < 2) { quality++; resize(); }
      frames = slow = 0;
    }
  }

  function sync() {
    cancelAnimationFrame(raf);
    raf = frames = slow = 0;
    if (document.hidden || window.ultronHidden) return;  // ultronHidden: set by hud_popup.py, WebView2 does not report it
    if (still.matches) { Object.assign(cur, target); level = 0; paint(0); return; }
    last = due = performance.now();
    raf = requestAnimationFrame(frame);
  }

  function use2d() {  // a canvas keeps its first context type for life, so the fallback needs a fresh one
    const fresh = canvas.cloneNode(false);
    canvas.replaceWith(fresh);
    canvas = fresh;
    renderer = canvasRenderer(canvas);
  }

  try { renderer = glRenderer(canvas); } catch (err) { console.warn('Ultron core: WebGL failed, using the 2D canvas.', err); }
  if (!renderer) use2d();
  canvas.addEventListener('webglcontextlost', function () { use2d(); resize(); });

  window.UltronCore = {
    renderer: function () { return renderer.name; },
    setState: function (name) {
      const next = PRESETS[name] ? name : 'idle';
      if (next === stateName) return;
      stateName = next; target = PRESETS[next];
      if (still.matches) sync();
    },
    setLevel: function (rms) { levelTarget = Math.min(1, Math.sqrt(Math.max(0, rms) * 6)); },
  };
  document.addEventListener('visibilitychange', sync);
  still.addEventListener('change', sync);
  window.addEventListener('resize', resize);
  resize();
  sync();
})();
