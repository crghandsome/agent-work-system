/* ── 3D 本体记忆图谱 · Cosmos Glass 专业级交互引擎（零外部依赖 · 60fps Canvas 3D） ── */
(function () {
  const LAYER_META = {
    person:     { label: '用户画像', color: '#38bdf8', rgb: '56,189,248',  yPlane: -150 },
    business:   { label: '公司业务', color: '#8b5cf6', rgb: '139,92,246',  yPlane: 0 },
    domain:     { label: '行业领域', color: '#f59e0b', rgb: '245,158,11',  yPlane: 150 },
    experience: { label: '经验记忆', color: '#10b981', rgb: '16,185,129',  yPlane: -55 },
  };
  const CANDIDATE_RGB = '244,114,182';
  const CANDIDATE_COLOR = '#f472b6';

  const ST = {
    raw: null,
    nodes: [],
    links: [],
    nodeMap: new Map(),
    revision: -1,
    pollTimer: null,
    rafId: null,
    // Camera
    rotX: 0.30,
    rotY: -0.52,
    velRotX: 0,
    velRotY: 0,
    panX: 0,
    panY: 0,
    zoom: 1.02,
    targetPanX: 0,
    targetPanY: 0,
    targetZoom: 1.02,
    autoRotate: true,
    // Layout & Physics
    layout: 'planes', // 'planes' | 'force' | 'sphere'
    physicsRunning: true,
    repulsion: 5600,
    linkDist: 122,
    nodeScale: 0.95,
    showEdgeLabels: false,
    showNodeLabels: true,
    showPhysicsPop: false,
    // Filters
    layers: { person: true, business: true, domain: true, experience: true, candidate: true },
    includeSuperseded: true,
    includeArchived: false,
    searchQuery: '',
    // Multi-Subject (每个人一个独立三层本体主体 + 共享公区投影)
    activeSubject: 'all', // 'all' (全景星系模式) | 'shared' (仅共享公区) | <subject_id> (单人三层+共享投影)
    selfSubjectId: 'per_self',
    subjects: [],
    subjectAnchors: new Map(), // subject_id -> { cx, cz, half, subject }
    projectedIds: new Set(),   // 单人模式下从 shared 公区自动投影进来的节点 ID
    subPickerOpen: false,
    subPickerQuery: '',
    pinnedSubjects: (() => {
      try {
        const arr = JSON.parse(localStorage.getItem('o3d_pinned_subjects') || '[]');
        return Array.isArray(arr) ? arr.slice(0, 3) : [];
      } catch { return []; }
    })(),
    // Interaction
    hoveredId: null,
    selectedId: null,
    bridgeEdgeKeys: new Set(),
    bridgeNodeIds: new Set(),
    draggingNode: null,
    dragMode: null,
    lastMouse: { x: 0, y: 0 },
    mouseDownPos: { x: 0, y: 0 },
    // Drawer
    drawerOpen: false,
    drawerTab: 'inspect',
    pulseMap: new Map(),
    auditLogs: [],
    stars: Array.from({ length: 70 }, () => ({
      x: (Math.random() - 0.5) * 1400,
      y: (Math.random() - 0.5) * 900,
      z: (Math.random() - 0.5) * 1200,
      r: 0.6 + Math.random() * 1.1,
      a: 0.12 + Math.random() * 0.25,
    })),
  };

  function nodeColor(n) {
    if (n.entity_type === 'CandidateEntity' || (n.labels || []).includes('CandidateEntity')) return CANDIDATE_COLOR;
    if (n.validity === 'SUPERSEDED') return '#64748b';
    if (n.validity === 'ARCHIVED') return '#475569';
    return (LAYER_META[n.layer] || LAYER_META.business).color;
  }

  function nodeRgb(n) {
    if (n.entity_type === 'CandidateEntity' || (n.labels || []).includes('CandidateEntity')) return CANDIDATE_RGB;
    if (n.validity === 'SUPERSEDED') return '100,116,139';
    if (n.validity === 'ARCHIVED') return '71,85,105';
    return (LAYER_META[n.layer] || LAYER_META.business).rgb;
  }

  function nodeRadius(n) {
    const base = n.layer === 'experience' ? 8.5 : (n.rigidity === 'HARD' ? 11 : 8.8);
    const degBoost = Math.min(5.5, (n._degree || 0) * 0.65);
    return (base + degBoost) * ST.nodeScale;
  }

  function getNodeSubjectId(n) {
    if (!n) return ST.selfSubjectId || 'per_self';
    if (n.subject_id) return n.subject_id;
    if (n.entity_type === 'Self' || n.entity_type === 'Person') return n.node_id;
    return ST.selfSubjectId || 'per_self';
  }

  function computeProjectedIds(subjectId) {
    const proj = new Set();
    if (!subjectId || subjectId === 'all' || subjectId === 'shared') {
      ST.projectedIds = proj;
      return;
    }
    const ownIds = new Set();
    for (const n of ST.nodes) {
      if (getNodeSubjectId(n) === subjectId) ownIds.add(n.node_id);
    }
    // Pass 1: 直接与该主体任意节点相连的 shared 共享节点
    const pass1 = new Set();
    for (const l of ST.links) {
      const aOwn = ownIds.has(l.source);
      const bOwn = ownIds.has(l.target);
      if (aOwn && !bOwn) {
        const nb = ST.nodeMap.get(l.target);
        if (nb && getNodeSubjectId(nb) === 'shared') pass1.add(nb.node_id);
      } else if (bOwn && !aOwn) {
        const na = ST.nodeMap.get(l.source);
        if (na && getNodeSubjectId(na) === 'shared') pass1.add(na.node_id);
      }
    }
    for (const id of pass1) proj.add(id);

    // Pass 2: 与 Pass 1 共享业务节点直接相连的 shared 业务/行业/经验节点（补全上下游上下文）
    for (const l of ST.links) {
      const aP1 = pass1.has(l.source);
      const bP1 = pass1.has(l.target);
      if (aP1 && !ownIds.has(l.target)) {
        const nb = ST.nodeMap.get(l.target);
        if (nb && getNodeSubjectId(nb) === 'shared') proj.add(nb.node_id);
      } else if (bP1 && !ownIds.has(l.source)) {
        const na = ST.nodeMap.get(l.source);
        if (na && getNodeSubjectId(na) === 'shared') proj.add(na.node_id);
      }
    }

    // 对 Self 本人：若共享业务/行业节点挂在公司全局下，也一并投影进“我”的三层视角
    if (subjectId === ST.selfSubjectId) {
      for (const n of ST.nodes) {
        if (getNodeSubjectId(n) === 'shared') proj.add(n.node_id);
      }
    }
    ST.projectedIds = proj;
  }

  function isNodeVisible(n) {
    if (ST.activeSubject && ST.activeSubject !== 'all') {
      const sid = getNodeSubjectId(n);
      if (ST.activeSubject === 'shared') {
        if (sid !== 'shared') return false;
      } else if (sid !== ST.activeSubject && !ST.projectedIds.has(n.node_id)) {
        return false;
      }
    }
    const isCand = n.entity_type === 'CandidateEntity' || (n.labels || []).includes('CandidateEntity');
    if (isCand && !ST.layers.candidate) return false;
    if (!isCand && !ST.layers[n.layer]) return false;
    if (n.validity === 'SUPERSEDED' && !ST.includeSuperseded) return false;
    if (n.validity === 'ARCHIVED' && !ST.includeArchived) return false;
    if (ST.searchQuery) {
      const q = ST.searchQuery.toLowerCase();
      const hay = `${n.canonical_name || ''} ${(n.aliases || []).join(' ')} ${n.entity_type || ''} ${n.summary_md || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function computeSubjectAnchors() {
    const anchors = new Map();
    const subs = ST.subjects || [];
    const selfSub = subs.find(s => s.is_self || s.subject_id === ST.selfSubjectId);
    const others = subs.filter(s => s !== selfSub);
    if (selfSub) {
      anchors.set(selfSub.subject_id, { cx: 0, cz: 0, half: 112, subject: selfSub });
    } else if (ST.selfSubjectId) {
      anchors.set(ST.selfSubjectId, { cx: 0, cz: 0, half: 112, subject: { subject_id: ST.selfSubjectId, canonical_name: '我', is_self: true } });
    }
    const nOthers = others.length;
    const ringR = Math.max(275, 220 + nOthers * 24);
    others.forEach((s, i) => {
      const ang = (Math.PI * 2 * i) / Math.max(1, nOthers) - Math.PI / 2;
      anchors.set(s.subject_id, {
        cx: Math.cos(ang) * ringR,
        cz: Math.sin(ang) * ringR,
        half: 76,
        subject: s,
      });
    });
    ST.subjectAnchors = anchors;
  }

  function getLayerYForMode(layer) {
    if (ST.activeSubject === 'all') {
      if (layer === 'person') return -115;
      if (layer === 'domain') return 115;
      if (layer === 'experience') return -42;
      return 0;
    }
    return (LAYER_META[layer] || LAYER_META.business).yPlane;
  }

  function project(x, y, z, w, h) {
    const cosY = Math.cos(ST.rotY), sinY = Math.sin(ST.rotY);
    const cosX = Math.cos(ST.rotX), sinX = Math.sin(ST.rotX);
    const x1 = x * cosY - z * sinY;
    const z1 = x * sinY + z * cosY;
    const y2 = y * cosX - z1 * sinX;
    const z2 = y * sinX + z1 * cosX;

    const fov = 780;
    const camDist = 680;
    const depth = camDist + z2;
    if (depth < 45) return null;
    const scale = (fov / depth) * ST.zoom;
    return { sx: w / 2 + ST.panX + x1 * scale, sy: h / 2 + ST.panY + y2 * scale, scale, z: z2 };
  }

  function unprojectDelta(dx, dy, z2) {
    const scale = (780 / Math.max(80, 680 + z2)) * ST.zoom;
    const wx = dx / scale, wy = dy / scale;
    const cosY = Math.cos(-ST.rotY), sinY = Math.sin(-ST.rotY);
    const cosX = Math.cos(-ST.rotX), sinX = Math.sin(-ST.rotX);
    const y1 = wy * cosX, z1 = wy * sinX;
    return { dx: wx * cosY - z1 * sinY, dy: y1, dz: wx * sinY + z1 * cosY };
  }

  function ingestGraphData(data, isLiveSync = false) {
    ST.raw = data;
    ST.revision = data.revision ?? 0;
    if (data.self_subject_id) ST.selfSubjectId = data.self_subject_id;
    ST.subjects = Array.isArray(data.subjects) ? data.subjects : [];
    if (ST.activeSubject !== 'all' && ST.activeSubject !== 'shared' && !ST.subjects.some(s => s.subject_id === ST.activeSubject)) {
      ST.activeSubject = 'all';
    }
    computeSubjectAnchors();

    const now = performance.now();
    const prevMap = ST.nodeMap;
    const nextMap = new Map();
    const newNodes = [];

    const degCount = {};
    for (const l of (data.links || [])) {
      degCount[l.source] = (degCount[l.source] || 0) + 1;
      degCount[l.target] = (degCount[l.target] || 0) + 1;
    }

    (data.nodes || []).forEach((n, idx) => {
      const old = prevMap.get(n.node_id);
      const sid = getNodeSubjectId(n);
      const anchor = ST.subjectAnchors.get(sid) || { cx: 0, cz: 0, half: 90 };
      const layerY = getLayerYForMode(n.layer);
      let x, y, z, vx = 0, vy = 0, vz = 0, pinned = false;
      if (old) {
        x = old.x; y = old.y; z = old.z;
        vx = old.vx; vy = old.vy; vz = old.vz;
        pinned = old.pinned;
        if (isLiveSync && (old.entity_type !== n.entity_type || old.validity !== n.validity || old.rigidity !== n.rigidity || old.subject_id !== n.subject_id)) {
          ST.pulseMap.set(n.node_id, now + 5000);
        }
      } else {
        const angle = (idx * 2.39996) % (Math.PI * 2);
        const isRoot = n.entity_type === 'Self' || n.entity_type === 'Person';
        const baseCx = ST.activeSubject === 'all' ? anchor.cx : 0;
        const baseCz = ST.activeSubject === 'all' ? anchor.cz : 0;
        const radius = isRoot ? 6 : (ST.activeSubject === 'all' ? (24 + (idx % 4) * 14) : (95 + (idx % 5) * 42));
        x = baseCx + Math.cos(angle) * radius;
        z = baseCz + Math.sin(angle) * radius;
        y = layerY + (Math.random() - 0.5) * 20;
        if (isLiveSync) ST.pulseMap.set(n.node_id, now + 5500);
      }
      const item = { ...n, subject_id: sid, x, y, z, vx, vy, vz, pinned, _degree: degCount[n.node_id] || 0 };
      nextMap.set(n.node_id, item);
      newNodes.push(item);
    });

    ST.nodes = newNodes;
    ST.nodeMap = nextMap;
    ST.links = (data.links || []).filter(l => nextMap.has(l.source) && nextMap.has(l.target));
    computeProjectedIds(ST.activeSubject);
    if (ST.selectedId && !nextMap.has(ST.selectedId)) ST.selectedId = null;

    const badge = document.getElementById('o3d-sync-badge');
    if (badge) {
      badge.innerHTML = `<span class="o3d-live-dot"></span>Neo4j · rev #${ST.revision}${isLiveSync && data.last_reason ? ' · ' + esc(data.last_reason) : ''}`;
      if (isLiveSync) {
        badge.classList.add('flash');
        setTimeout(() => badge.classList.remove('flash'), 1800);
      }
    }
    renderSubjectBar();
    updateTopCounters();
    renderDrawerContent();
  }

  function stepPhysics() {
    const nodes = ST.nodes;
    const nCount = nodes.length;
    if (!nCount) return;

    if (ST.layout === 'sphere') {
      const sorted = [...nodes].sort((a, b) => (b._degree || 0) - (a._degree || 0));
      sorted.forEach((n, i) => {
        if (n.pinned || ST.draggingNode === n) return;
        const r = i < 3 ? 72 : (i < 12 ? 175 : 265);
        const phi = Math.acos(1 - 2 * ((i + 0.5) / Math.max(1, nCount)));
        const theta = Math.PI * (1 + Math.sqrt(5)) * i;
        n.x += (r * Math.sin(phi) * Math.cos(theta) - n.x) * 0.06;
        n.y += (r * Math.cos(phi) - n.y) * 0.06;
        n.z += (r * Math.sin(phi) * Math.sin(theta) - n.z) * 0.06;
      });
      return;
    }

    const isPanorama = ST.activeSubject === 'all' && ST.layout === 'planes' && ST.subjectAnchors.size > 1;
    const rep = isPanorama ? ST.repulsion * 0.42 : ST.repulsion;
    const distTarget = isPanorama ? ST.linkDist * 0.52 : ST.linkDist;

    for (let i = 0; i < nCount; i++) {
      const a = nodes[i];
      if (!isNodeVisible(a)) continue;
      for (let j = i + 1; j < nCount; j++) {
        const b = nodes[j];
        if (!isNodeVisible(b)) continue;
        // 全景模式下主要在同主体内部排斥，避免跨主体远距互相推歪立柱
        if (isPanorama && getNodeSubjectId(a) !== getNodeSubjectId(b)) continue;
        const dx = a.x - b.x, dy = a.y - b.y, dz = a.z - b.z;
        const d2 = dx * dx + dy * dy + dz * dz + 160;
        let f = rep / d2;
        if (f > 14) f = 14;
        const inv = f / Math.sqrt(d2);
        if (!a.pinned && ST.draggingNode !== a) { a.vx += dx * inv; a.vy += dy * inv; a.vz += dz * inv; }
        if (!b.pinned && ST.draggingNode !== b) { b.vx -= dx * inv; b.vy -= dy * inv; b.vz -= dz * inv; }
      }
    }

    for (const l of ST.links) {
      const a = ST.nodeMap.get(l.source), b = ST.nodeMap.get(l.target);
      if (!a || !b || !isNodeVisible(a) || !isNodeVisible(b)) continue;
      const crossSub = getNodeSubjectId(a) !== getNodeSubjectId(b);
      if (isPanorama && crossSub) continue; // 全景模式下跨主体边作为光弧连接，不拉变形各自立柱
      const dx = b.x - a.x, dy = b.y - a.y, dz = b.z - a.z;
      const d = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1;
      const target = l.rel_type === 'ANCHORED_TO' ? distTarget * 0.78 : distTarget;
      const k = l.rel_type === 'ANCHORED_TO' ? 0.018 : 0.013;
      const f = (d - target) * k;
      const fx = (dx / d) * f, fy = (dy / d) * f, fz = (dz / d) * f;
      if (!a.pinned && ST.draggingNode !== a) { a.vx += fx; a.vy += fy; a.vz += fz; }
      if (!b.pinned && ST.draggingNode !== b) { b.vx -= fx; b.vy -= fy; b.vz -= fz; }
    }

    for (const n of nodes) {
      if (n.pinned || ST.draggingNode === n) { n.vx = n.vy = n.vz = 0; continue; }
      if (isPanorama) {
        const sid = getNodeSubjectId(n);
        const isShared = sid === 'shared';
        const anc = isShared ? { cx: 0, cz: 0, half: 145 } : (ST.subjectAnchors.get(sid) || { cx: 0, cz: 0, half: 80 });
        const isRoot = n.entity_type === 'Self' || n.entity_type === 'Person';
        const pull = isRoot ? 0.06 : (isShared ? 0.012 : 0.022);
        n.vx += (anc.cx - n.x) * pull;
        n.vz += (anc.cz - n.z) * pull;
        const planeY = getLayerYForMode(n.layer);
        n.vy += (planeY - n.y) * 0.055;
      } else {
        n.vx -= n.x * 0.0036;
        n.vz -= n.z * 0.0036;
        if (ST.layout === 'planes') {
          const planeY = getLayerYForMode(n.layer);
          n.vy += (planeY - n.y) * 0.048;
        } else {
          n.vy -= n.y * 0.0036;
        }
      }
      n.vx *= 0.84; n.vy *= 0.84; n.vz *= 0.84;
      n.x += Math.max(-16, Math.min(16, n.vx));
      n.y += Math.max(-16, Math.min(16, n.vy));
      n.z += Math.max(-16, Math.min(16, n.vz));
    }
  }

  // ── 绘制 3D 透视玻璃平面（单主体全尺寸三层 / 全景多主体微型三层立柱） ──
  function drawGlassPlanes(ctx, w, h) {
    if (ST.activeSubject === 'all' && ST.subjectAnchors.size > 1) {
      const yLevels = [
        { key: 'person',   y: -115, rgb: '56,189,248' },
        { key: 'business', y: 0,    rgb: '139,92,246' },
        { key: 'domain',   y: 115,  rgb: '245,158,11' },
      ];
      for (const [sid, anc] of ST.subjectAnchors.entries()) {
        const { cx, cz, half, subject } = anc;
        const isSelf = Boolean(subject?.is_self || sid === ST.selfSubjectId);

        // 竖向四角立柱连线（构成“三层实体”建筑感）
        const corners = [[-half, -half], [half, -half], [half, half], [-half, half]];
        ctx.save();
        ctx.strokeStyle = isSelf ? 'rgba(56,189,248,0.20)' : 'rgba(148,163,184,0.12)';
        ctx.lineWidth = isSelf ? 1.1 : 0.8;
        ctx.setLineDash([3, 4]);
        for (const [ox, oz] of corners) {
          const topP = project(cx + ox, -115, cz + oz, w, h);
          const botP = project(cx + ox, 115, cz + oz, w, h);
          if (topP && botP) {
            ctx.beginPath();
            ctx.moveTo(topP.sx, topP.sy);
            ctx.lineTo(botP.sx, botP.sy);
            ctx.stroke();
          }
        }
        ctx.restore();

        // 三层微型玻璃板
        for (const pl of yLevels) {
          if (!ST.layers[pl.key]) continue;
          const c = [
            project(cx - half, pl.y, cz - half, w, h),
            project(cx + half, pl.y, cz - half, w, h),
            project(cx + half, pl.y, cz + half, w, h),
            project(cx - half, pl.y, cz + half, w, h),
          ];
          if (c.some(p => !p)) continue;
          ctx.save();
          ctx.beginPath();
          ctx.moveTo(c[0].sx, c[0].sy);
          for (let i = 1; i < 4; i++) ctx.lineTo(c[i].sx, c[i].sy);
          ctx.closePath();
          ctx.fillStyle = `rgba(${pl.rgb},${isSelf ? 0.048 : 0.032})`;
          ctx.fill();
          ctx.strokeStyle = `rgba(${pl.rgb},${isSelf ? 0.34 : 0.20})`;
          ctx.lineWidth = isSelf ? 1.2 : 0.9;
          ctx.stroke();
          ctx.restore();
        }

        // 立柱顶部人物标题铭牌
        const hdr = project(cx, -148, cz, w, h);
        if (hdr) {
          const lc = subject?.layer_counts || {};
          const title = (isSelf ? '★ ' : '') + (subject?.canonical_name || sid);
          const subTag = !isSelf && subject?.relation_to_self ? ` · ${subject.relation_to_self}` : '';
          const pCnt = subject?.projected_shared_count || 0;
          const meta = `${lc.person || 0}P/${lc.business || 0}B/${lc.domain || 0}D${pCnt ? ` +${pCnt}共享` : ''}`;
          const label = `${title}${subTag}  [${meta}]`;
          ctx.save();
          ctx.font = `${isSelf ? '700' : '600'} 10.5px "Inter", "PingFang SC", sans-serif`;
          const tw = ctx.measureText(label).width + 16;
          const th = 20;
          ctx.fillStyle = isSelf ? 'rgba(14,116,144,0.45)' : 'rgba(15,23,42,0.72)';
          ctx.strokeStyle = isSelf ? 'rgba(56,189,248,0.62)' : 'rgba(148,163,184,0.26)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.roundRect(hdr.sx - tw / 2, hdr.sy - th / 2, tw, th, 999);
          ctx.fill();
          ctx.stroke();
          ctx.fillStyle = isSelf ? '#e0f2fe' : '#cbd5e1';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText(label, hdr.sx, hdr.sy + 0.5);
          ctx.restore();
        }
      }

      // 若存在共享业务/行业节点，在中心底座绘制虚线“共享公区平台”光框
      const sharedTotal = ST.raw?.shared_stats?.total || 0;
      if (sharedTotal > 0) {
        const shHalf = 162;
        for (const pl of [
          { key: 'business', y: 0,   rgb: '139,92,246', tag: 'SHARED · 共享业务公区' },
          { key: 'domain',   y: 115, rgb: '245,158,11', tag: 'SHARED · 共享行业公区' },
        ]) {
          if (!ST.layers[pl.key]) continue;
          const c = [
            project(-shHalf, pl.y, -shHalf, w, h),
            project(shHalf,  pl.y, -shHalf, w, h),
            project(shHalf,  pl.y,  shHalf, w, h),
            project(-shHalf, pl.y,  shHalf, w, h),
          ];
          if (c.some(p => !p)) continue;
          ctx.save();
          ctx.setLineDash([5, 4]);
          ctx.beginPath();
          ctx.moveTo(c[0].sx, c[0].sy);
          for (let i = 1; i < 4; i++) ctx.lineTo(c[i].sx, c[i].sy);
          ctx.closePath();
          ctx.fillStyle = `rgba(${pl.rgb},0.022)`;
          ctx.fill();
          ctx.strokeStyle = `rgba(${pl.rgb},0.28)`;
          ctx.lineWidth = 1;
          ctx.stroke();
          ctx.setLineDash([]);
          ctx.font = '600 9.5px "JetBrains Mono", sans-serif';
          ctx.fillStyle = `rgba(${pl.rgb},0.65)`;
          ctx.textAlign = 'left';
          ctx.fillText(pl.tag, c[0].sx + 8, c[0].sy - 6);
          ctx.restore();
        }
      }
      return;
    }

    const activeSubObj = ST.subjects.find(s => s.subject_id === ST.activeSubject);
    const subPrefix = ST.activeSubject === 'shared' ? '共享公区 · ' : (activeSubObj ? `${activeSubObj.canonical_name} · ` : '');
    const planes = [
      { key: 'person',   y: -150, rgb: '56,189,248',  tag: `PERSON · ${subPrefix}用户画像本体` },
      { key: 'business', y: 0,    rgb: '139,92,246',  tag: `BUSINESS · ${subPrefix}公司/个人业务本体` },
      { key: 'domain',   y: 150,  rgb: '245,158,11',  tag: `DOMAIN · ${subPrefix}行业领域本体` },
    ];
    const half = 285;
    for (const pl of planes) {
      if (!ST.layers[pl.key]) continue;
      const c = [
        project(-half, pl.y, -half, w, h),
        project(half,  pl.y, -half, w, h),
        project(half,  pl.y,  half, w, h),
        project(-half, pl.y,  half, w, h),
      ];
      if (c.some(p => !p)) continue;

      ctx.save();
      ctx.beginPath();
      ctx.moveTo(c[0].sx, c[0].sy);
      for (let i = 1; i < 4; i++) ctx.lineTo(c[i].sx, c[i].sy);
      ctx.closePath();
      ctx.fillStyle = `rgba(${pl.rgb},0.028)`;
      ctx.fill();
      ctx.strokeStyle = `rgba(${pl.rgb},0.16)`;
      ctx.lineWidth = 1;
      ctx.stroke();

      // 细腻的内部经纬参考线（3 条）
      ctx.strokeStyle = `rgba(${pl.rgb},0.055)`;
      for (let t = -0.5; t <= 0.5; t += 0.5) {
        const g1 = project(t * half, pl.y, -half, w, h), g2 = project(t * half, pl.y, half, w, h);
        const g3 = project(-half, pl.y, t * half, w, h), g4 = project(half, pl.y, t * half, w, h);
        if (g1 && g2) { ctx.beginPath(); ctx.moveTo(g1.sx, g1.sy); ctx.lineTo(g2.sx, g2.sy); ctx.stroke(); }
        if (g3 && g4) { ctx.beginPath(); ctx.moveTo(g3.sx, g3.sy); ctx.lineTo(g4.sx, g4.sy); ctx.stroke(); }
      }

      // 平面角标
      ctx.font = '600 10px "JetBrains Mono", "Inter", sans-serif';
      ctx.fillStyle = `rgba(${pl.rgb},0.55)`;
      ctx.textAlign = 'left';
      ctx.fillText(pl.tag, c[0].sx + 10, c[0].sy - 7);
      ctx.restore();
    }
  }

  function renderFrame() {
    const canvas = document.getElementById('o3d-canvas');
    if (!canvas) { ST.rafId = null; return; }
    const ctx = canvas.getContext('2d');
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(320, Math.floor(rect.width));
    const h = Math.max(320, Math.floor(rect.height));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    if (!ST.dragMode) {
      if (ST.autoRotate && !ST.selectedId) ST.rotY += 0.0018;
      ST.rotY += ST.velRotY;
      ST.rotX = Math.max(-1.42, Math.min(1.42, ST.rotX + ST.velRotX));
      ST.velRotX *= 0.90;
      ST.velRotY *= 0.90;
    }
    ST.panX += (ST.targetPanX - ST.panX) * 0.14;
    ST.panY += (ST.targetPanY - ST.panY) * 0.14;
    ST.zoom += (ST.targetZoom - ST.zoom) * 0.14;

    if (ST.physicsRunning) stepPhysics();

    // 沉浸式深空黑曜石背景（在浅色/深色系统主题下都保持高级电影感）
    const bgGrad = ctx.createRadialGradient(w * 0.5, h * 0.45, 30, w * 0.5, h * 0.5, Math.max(w, h) * 0.78);
    bgGrad.addColorStop(0, '#0f172a');
    bgGrad.addColorStop(0.55, '#090e1a');
    bgGrad.addColorStop(1, '#04070e');
    ctx.fillStyle = bgGrad;
    ctx.fillRect(0, 0, w, h);

    // 微弱远景星尘
    for (const s of ST.stars) {
      const sp = project(s.x, s.y, s.z, w, h);
      if (!sp || sp.sx < 0 || sp.sx > w || sp.sy < 0 || sp.sy > h) continue;
      ctx.fillStyle = `rgba(148,163,184,${s.a * Math.min(1, sp.scale)})`;
      ctx.beginPath();
      ctx.arc(sp.sx, sp.sy, s.r, 0, Math.PI * 2);
      ctx.fill();
    }

    if (ST.layout === 'planes') drawGlassPlanes(ctx, w, h);

    const projMap = new Map();
    const visNodes = [];
    for (const n of ST.nodes) {
      if (!isNodeVisible(n)) continue;
      const p = project(n.x, n.y, n.z, w, h);
      if (!p) continue;
      projMap.set(n.node_id, p);
      visNodes.push({ n, p });
    }

    const focusSet = new Set();
    if (ST.selectedId) {
      focusSet.add(ST.selectedId);
      for (const l of ST.links) {
        if (l.source === ST.selectedId) focusSet.add(l.target);
        if (l.target === ST.selectedId) focusSet.add(l.source);
      }
    }
    const hasBridge = ST.bridgeNodeIds.size > 0;
    const now = performance.now();

    // ── 绘制平滑 3D 弧形关系边 + 光流脉冲粒子 ──
    for (let idx = 0; idx < ST.links.length; idx++) {
      const l = ST.links[idx];
      const pa = projMap.get(l.source), pb = projMap.get(l.target);
      if (!pa || !pb) continue;
      const ek = `${l.source}|${l.rel_type}|${l.target}`;
      const rk = `${l.target}|${l.rel_type}|${l.source}`;
      const isBridge = ST.bridgeEdgeKeys.has(ek) || ST.bridgeEdgeKeys.has(rk);
      const isFocus = isBridge || (ST.selectedId && (l.source === ST.selectedId || l.target === ST.selectedId))
        || (ST.hoveredId && (l.source === ST.hoveredId || l.target === ST.hoveredId));
      const dimmed = (hasBridge && !isBridge) || (ST.selectedId && !hasBridge && !isFocus);

      const mx = (pa.sx + pb.sx) / 2;
      const my = (pa.sy + pb.sy) / 2;
      const dx = pb.sx - pa.sx, dy = pb.sy - pa.sy;
      const dist = Math.hypot(dx, dy) || 1;
      const curve = Math.min(26, dist * 0.11) * (idx % 2 === 0 ? 1 : -1);
      const cx = mx - (dy / dist) * curve;
      const cy = my + (dx / dist) * curve;

      ctx.save();
      ctx.beginPath();
      if (l.rel_type === 'ANCHORED_TO') ctx.setLineDash([4, 4]);
      else if (l.rel_type === 'SUPERSEDES') ctx.setLineDash([2, 3]);
      ctx.moveTo(pa.sx, pa.sy);
      ctx.quadraticCurveTo(cx, cy, pb.sx, pb.sy);

      const na = ST.nodeMap.get(l.source), nb = ST.nodeMap.get(l.target);
      const isCrossSub = Boolean(na && nb && getNodeSubjectId(na) !== getNodeSubjectId(nb));
      let strokeCol = 'rgba(148,163,184,0.22)';
      let lw = 0.9;
      if (isBridge) {
        strokeCol = '#22d3ee'; lw = 2.6;
        ctx.shadowColor = '#22d3ee'; ctx.shadowBlur = 10;
      } else if (isCrossSub && ST.activeSubject === 'all') {
        strokeCol = dimmed ? 'rgba(56,189,248,0.10)' : (isFocus ? 'rgba(56,189,248,0.95)' : 'rgba(56,189,248,0.58)');
        lw = isFocus ? 2.2 : 1.5;
      } else if (l.rel_type === 'ANCHORED_TO') {
        strokeCol = dimmed ? 'rgba(16,185,129,0.06)' : (isFocus ? 'rgba(52,211,153,0.85)' : 'rgba(16,185,129,0.40)');
        lw = isFocus ? 1.8 : 1.05;
      } else if (l.rel_type === 'SUPERSEDES') {
        strokeCol = dimmed ? 'rgba(244,63,94,0.07)' : 'rgba(244,63,94,0.58)';
        lw = 1.25;
      } else if (l.rel_type === 'EXTENDS' || l.rel_type === 'IN_DOMAIN') {
        strokeCol = dimmed ? 'rgba(245,158,11,0.07)' : (isFocus ? 'rgba(251,191,36,0.88)' : 'rgba(245,158,11,0.36)');
        lw = isFocus ? 1.8 : 1.1;
      } else {
        strokeCol = dimmed ? 'rgba(148,163,184,0.055)' : (isFocus ? 'rgba(165,180,252,0.85)' : 'rgba(148,163,184,0.22)');
        lw = isFocus ? 1.7 : 0.9;
      }
      ctx.strokeStyle = strokeCol;
      ctx.lineWidth = lw;
      ctx.stroke();
      ctx.restore();

      // 流动光粒（仅在高亮边 / 桥接边 / 跨主体人际边 / 经验挂载边上轻柔流动）
      if (!dimmed && (isBridge || isFocus || isCrossSub || l.rel_type === 'ANCHORED_TO')) {
        const t = ((now * 0.00042 + idx * 0.17) % 1);
        const it = 1 - t;
        const px = it * it * pa.sx + 2 * it * t * cx + t * t * pb.sx;
        const py = it * it * pa.sy + 2 * it * t * cy + t * t * pb.sy;
        ctx.fillStyle = isBridge ? '#67e8f9' : (isCrossSub ? '#38bdf8' : (l.rel_type === 'ANCHORED_TO' ? '#6ee7b7' : '#c7d2fe'));
        ctx.beginPath();
        ctx.arc(px, py, isBridge ? 2.6 : (isCrossSub ? 2.1 : 1.8), 0, Math.PI * 2);
        ctx.fill();
      }

      // 仅在开启或高亮或跨主体人际边时显示精致边标签
      if ((ST.showEdgeLabels && !dimmed) || isBridge || isFocus || (isCrossSub && ST.activeSubject === 'all' && !dimmed)) {
        const tx = 0.25 * pa.sx + 0.5 * cx + 0.25 * pb.sx;
        const ty = 0.25 * pa.sy + 0.5 * cy + 0.25 * pb.sy;
        ctx.font = '500 9px "JetBrains Mono", monospace';
        ctx.textAlign = 'center';
        ctx.fillStyle = isBridge ? '#67e8f9' : 'rgba(203,213,225,0.72)';
        ctx.fillText(l.proposed_rel ? `${l.rel_type}:${l.proposed_rel}` : l.rel_type, tx, ty - 3);
      }
    }

    // ── 按深度绘制精密发光玻璃节点 ──
    visNodes.sort((a, b) => b.p.z - a.p.z);
    const labelQueue = [];

    for (const { n, p } of visNodes) {
      const r = Math.max(4, nodeRadius(n) * p.scale);
      const col = nodeColor(n);
      const rgb = nodeRgb(n);
      const isSel = n.node_id === ST.selectedId;
      const isHov = n.node_id === ST.hoveredId;
      const isBridge = ST.bridgeNodeIds.has(n.node_id);
      const dimmed = (hasBridge && !isBridge) || (ST.selectedId && !hasBridge && !focusSet.has(n.node_id));
      const depthFade = Math.max(0.42, Math.min(1, 1.15 - (p.z + 260) / 920));

      ctx.save();
      ctx.globalAlpha = dimmed ? 0.16 : (n.validity === 'SUPERSEDED' ? 0.48 : depthFade);

      // 进化脉冲光环
      const pulseExp = ST.pulseMap.get(n.node_id);
      if (pulseExp && pulseExp > now) {
        const ph = (now % 1200) / 1200;
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, r + ph * 26, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(52,211,153,${(1 - ph) * 0.95})`;
        ctx.lineWidth = 2;
        ctx.stroke();
      } else if (pulseExp) {
        ST.pulseMap.delete(n.node_id);
      }

      // 柔和外光晕
      const glowR = r * (isSel || isHov || isBridge ? 3.0 : 2.1);
      const gGrad = ctx.createRadialGradient(p.sx, p.sy, r * 0.3, p.sx, p.sy, glowR);
      gGrad.addColorStop(0, `rgba(${isBridge ? '34,211,238' : rgb},${isSel || isHov ? 0.42 : 0.22})`);
      gGrad.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = gGrad;
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, glowR, 0, Math.PI * 2);
      ctx.fill();

      // HARD 硬红线精密双外环 / 共享投影节点虚线外环
      const isSharedProj = ST.activeSubject !== 'all' && ST.activeSubject !== 'shared' && ST.projectedIds.has(n.node_id);
      if (isSharedProj && !isSel && !isBridge) {
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, r + 5.2, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(251,191,36,0.72)';
        ctx.lineWidth = 1.2;
        ctx.stroke();
        ctx.restore();
      }
      if (n.rigidity === 'HARD' || isSel || isBridge) {
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, r + 4.5, 0, Math.PI * 2);
        ctx.strokeStyle = isBridge ? '#22d3ee' : (isSel ? '#f8fafc' : `rgba(${rgb},0.72)`);
        ctx.lineWidth = isSel || isBridge ? 1.8 : 1.1;
        ctx.stroke();
      }

      // 节点内核：经验卡为精致六边形晶体框，本体实体为暗核发光玻璃球
      if (n.layer === 'experience') {
        ctx.beginPath();
        for (let k = 0; k < 6; k++) {
          const ang = (Math.PI / 3) * k - Math.PI / 6;
          const vx = p.sx + Math.cos(ang) * r * 1.18;
          const vy = p.sy + Math.sin(ang) * r * 1.18;
          if (k === 0) ctx.moveTo(vx, vy); else ctx.lineTo(vx, vy);
        }
        ctx.closePath();
        ctx.fillStyle = `rgba(6, 28, 24, 0.92)`;
        ctx.fill();
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.8;
        ctx.stroke();
        // 内部微光晶核
        ctx.fillStyle = col;
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, r * 0.38, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.beginPath();
        ctx.arc(p.sx, p.sy, r, 0, Math.PI * 2);
        const core = ctx.createRadialGradient(p.sx, p.sy, 0, p.sx, p.sy, r);
        core.addColorStop(0, `rgba(${rgb},0.92)`);
        core.addColorStop(0.55, `rgba(${rgb},0.38)`);
        core.addColorStop(1, 'rgba(9,14,26,0.94)');
        ctx.fillStyle = core;
        ctx.fill();
        ctx.strokeStyle = `rgba(${rgb},0.92)`;
        ctx.lineWidth = 1.4;
        ctx.stroke();
      }

      if (n.pinned) {
        ctx.fillStyle = '#fbbf24';
        ctx.beginPath();
        ctx.arc(p.sx + r * 0.85, p.sy - r * 0.85, 2.6, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();

      if (ST.showNodeLabels && !dimmed) {
        const priority = (isSel ? 1000 : 0) + (isHov ? 900 : 0) + (isBridge ? 800 : 0)
          + (n.rigidity === 'HARD' ? 80 : 0) + (n._degree || 0) * 6 - p.z * 0.08;
        labelQueue.push({ n, p, r, priority, isSel, isHov, isBridge });
      }
    }

    // ── 防重叠智能文字标注（高优先级优先绘制，避免文字堆成一团） ──
    labelQueue.sort((a, b) => b.priority - a.priority);
    const occupied = [];
    for (const item of labelQueue) {
      const { n, p, r, isSel, isHov, isBridge } = item;
      const txt = n.canonical_name || n.title || n.node_id;
      const shortTxt = txt.length > 14 && !isSel && !isHov ? txt.slice(0, 13) + '…' : txt;
      const fz = isSel || isHov ? 12 : Math.max(9.5, Math.min(11.5, 10.6 * p.scale));
      ctx.font = `${isSel || isHov ? '600' : '500'} ${fz}px Inter, "PingFang SC", sans-serif`;
      const tw = ctx.measureText(shortTxt).width + 12;
      const th = fz + 7;
      const lx = p.sx - tw / 2;
      const ly = p.sy + r + 5;

      // 碰撞检测（选中/悬停/桥接强制显示，其余节点若重叠则优雅隐藏）
      const mustShow = isSel || isHov || isBridge;
      let hitBox = false;
      if (!mustShow) {
        for (const b of occupied) {
          if (lx < b.x + b.w && lx + tw > b.x && ly < b.y + b.h && ly + th > b.y) {
            hitBox = true; break;
          }
        }
      }
      if (hitBox) continue;
      occupied.push({ x: lx, y: ly, w: tw, h: th });

      ctx.save();
      ctx.fillStyle = isSel || isHov ? 'rgba(15,23,42,0.92)' : 'rgba(9,14,26,0.68)';
      ctx.strokeStyle = isSel ? 'rgba(248,250,252,0.45)' : (isBridge ? 'rgba(34,211,238,0.5)' : 'rgba(148,163,184,0.16)');
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(lx, ly, tw, th, 5);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = isSel || isHov ? '#f8fafc' : '#cbd5e1';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(shortTxt, p.sx, ly + th / 2 + 0.5);
      ctx.restore();
    }

    ST.rafId = requestAnimationFrame(renderFrame);
  }

  function hitTest(mx, my) {
    const canvas = document.getElementById('o3d-canvas');
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    let best = null, bestZ = Infinity;
    for (const n of ST.nodes) {
      if (!isNodeVisible(n)) continue;
      const p = project(n.x, n.y, n.z, rect.width, rect.height);
      if (!p) continue;
      const r = Math.max(9, nodeRadius(n) * p.scale + 5);
      const dx = mx - p.sx, dy = my - p.sy;
      if (dx * dx + dy * dy <= r * r && p.z < bestZ) { best = { n, p }; bestZ = p.z; }
    }
    return best;
  }

  function openDrawer(tab) {
    ST.drawerOpen = true;
    if (tab) ST.drawerTab = tab;
    const dr = document.getElementById('o3d-drawer');
    if (dr) dr.classList.add('open');
    renderDrawerContent();
    if (ST.drawerTab === 'prune') window._o3dLoadAudit();
  }

  function closeDrawer() {
    ST.drawerOpen = false;
    const dr = document.getElementById('o3d-drawer');
    if (dr) dr.classList.remove('open');
  }

  function flyToNode(nodeId) {
    const n = ST.nodeMap.get(nodeId);
    const canvas = document.getElementById('o3d-canvas');
    if (!n || !canvas) return;
    const rect = canvas.getBoundingClientRect();
    const p = project(n.x, n.y, n.z, rect.width, rect.height);
    if (!p) return;
    ST.targetPanX += (rect.width / 2 - p.sx);
    ST.targetPanY += (rect.height / 2 - p.sy);
    ST.targetZoom = Math.max(ST.targetZoom, 1.32);
    ST.selectedId = nodeId;
    openDrawer('inspect');
  }

  async function computeBridge(srcId, dstId) {
    try {
      const res = await api('/api/ltm/recall', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ entities: [srcId, dstId], template: 'bridge_entities', max_hops: 3 }),
      });
      ST.bridgeNodeIds.clear(); ST.bridgeEdgeKeys.clear();
      for (const n of (res.nodes || [])) ST.bridgeNodeIds.add(n.node_id);
      for (const e of (res.edges || [])) ST.bridgeEdgeKeys.add(`${e.src}|${e.rel_type}|${e.dst}`);
      const notice = document.getElementById('o3d-bridge-bar');
      if (notice) {
        const sName = ST.nodeMap.get(srcId)?.canonical_name || srcId;
        const dName = ST.nodeMap.get(dstId)?.canonical_name || dstId;
        notice.style.display = 'flex';
        notice.innerHTML = ST.bridgeNodeIds.size
          ? `<span>⚡ 最短路径：<b>${esc(sName)}</b> ↔ <b>${esc(dName)}</b>（${ST.bridgeNodeIds.size} 节点 · ${ST.bridgeEdgeKeys.size} 边）</span><button class="o3d-ibtn" onclick="window._o3dClearBridge()">清除</button>`
          : `<span>3 跳内未连通 <b>${esc(sName)}</b> 与 <b>${esc(dName)}</b></span><button class="o3d-ibtn" onclick="window._o3dClearBridge()">关闭</button>`;
      }
    } catch (e) { alert('桥接查询失败: ' + e.message); }
  }

  window._o3dClearBridge = () => {
    ST.bridgeNodeIds.clear(); ST.bridgeEdgeKeys.clear();
    const n = document.getElementById('o3d-bridge-bar');
    if (n) n.style.display = 'none';
  };

  function bindCanvasEvents(canvas) {
    canvas.oncontextmenu = e => e.preventDefault();
    canvas.onmousedown = e => {
      const rect = canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      ST.lastMouse = { x: mx, y: my }; ST.mouseDownPos = { x: mx, y: my };
      ST.velRotX = ST.velRotY = 0;
      if (e.button === 2 || (e.button === 0 && e.altKey)) { ST.dragMode = 'pan'; return; }
      const hit = hitTest(mx, my);
      if (hit && e.button === 0 && !e.shiftKey) {
        ST.dragMode = 'node'; ST.draggingNode = hit.n; ST.draggingNode._dragZ = hit.p.z;
      } else {
        ST.dragMode = e.shiftKey ? 'pan' : 'orbit';
      }
    };

    window.onmousemove = e => {
      const c = document.getElementById('o3d-canvas');
      if (!c) return;
      const rect = c.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const dx = mx - ST.lastMouse.x, dy = my - ST.lastMouse.y;
      ST.lastMouse = { x: mx, y: my };

      if (ST.dragMode === 'orbit') {
        ST.rotY += dx * 0.0068;
        ST.rotX = Math.max(-1.42, Math.min(1.42, ST.rotX + dy * 0.0068));
        ST.velRotY = dx * 0.0028; ST.velRotX = dy * 0.0028;
      } else if (ST.dragMode === 'pan') {
        ST.panX += dx; ST.panY += dy; ST.targetPanX = ST.panX; ST.targetPanY = ST.panY;
      } else if (ST.dragMode === 'node' && ST.draggingNode) {
        const d3 = unprojectDelta(dx, dy, ST.draggingNode._dragZ || 0);
        ST.draggingNode.x += d3.dx; ST.draggingNode.y += d3.dy; ST.draggingNode.z += d3.dz;
        ST.draggingNode.pinned = true;
      } else {
        const hit = hitTest(mx, my);
        ST.hoveredId = hit ? hit.n.node_id : null;
        c.style.cursor = hit ? 'pointer' : 'grab';
        const tip = document.getElementById('o3d-tooltip');
        if (tip) {
          if (hit) {
            const n = hit.n;
            tip.style.display = 'block';
            tip.style.left = Math.min(rect.width - 270, mx + 16) + 'px';
            tip.style.top = Math.max(14, my - 12) + 'px';
            tip.innerHTML = `
              <div style="display:flex;align-items:center;gap:6px;margin-bottom:4px">
                <span style="width:7px;height:7px;border-radius:50%;background:${nodeColor(n)};box-shadow:0 0 8px ${nodeColor(n)}"></span>
                <b style="font-size:12.5px;color:#f8fafc">${esc(n.canonical_name || n.title)}</b>
                <span style="font-size:10px;color:#94a3b8;font-family:monospace">${esc(n.proposed_type ? '候选:' + n.proposed_type : n.entity_type)}</span>
              </div>
              <div style="font-size:11px;color:#cbd5e1;line-height:1.5">${esc((n.summary_md || '').slice(0, 120))}</div>
              <div style="font-size:10px;color:#64748b;margin-top:5px">单击检视 · 双击聚焦 · 拖拽钉住 · Shift+单击桥接</div>`;
          } else {
            tip.style.display = 'none';
          }
        }
      }
    };

    window.onmouseup = e => {
      if (!ST.dragMode) return;
      const c = document.getElementById('o3d-canvas');
      if (c) {
        const rect = c.getBoundingClientRect();
        const mx = e.clientX - rect.left, my = e.clientY - rect.top;
        if (Math.hypot(mx - ST.mouseDownPos.x, my - ST.mouseDownPos.y) < 5) {
          const hit = hitTest(mx, my);
          if (hit) {
            if (e.shiftKey && ST.selectedId && ST.selectedId !== hit.n.node_id) {
              computeBridge(ST.selectedId, hit.n.node_id);
            } else {
              ST.selectedId = hit.n.node_id;
              openDrawer('inspect');
            }
          } else if (!e.shiftKey) {
            ST.selectedId = null;
            if (ST.drawerOpen && ST.drawerTab === 'inspect') closeDrawer();
          }
        }
      }
      ST.dragMode = null; ST.draggingNode = null;
    };

    canvas.ondblclick = e => {
      const rect = canvas.getBoundingClientRect();
      const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top);
      if (!hit) return;
      if (ST.activeSubject === 'all' && (hit.n.entity_type === 'Self' || hit.n.entity_type === 'Person')) {
        switchSubject(getNodeSubjectId(hit.n));
      } else {
        flyToNode(hit.n.node_id);
      }
    };

    canvas.onwheel = e => {
      e.preventDefault();
      ST.targetZoom = Math.max(0.32, Math.min(3.5, ST.targetZoom * (e.deltaY < 0 ? 1.12 : 0.89)));
    };
  }

  function switchSubject(subjectId) {
    const next = subjectId || 'all';
    ST.activeSubject = next;
    ST.selectedId = null;
    ST.physicsRunning = true;
    computeSubjectAnchors();
    computeProjectedIds(next);
    // 切换模式时温和重置节点初始坐标，避免跨模式长距离飞越
    ST.nodes.forEach((n, idx) => {
      if (n.pinned) return;
      const sid = getNodeSubjectId(n);
      const isShared = sid === 'shared';
      const anc = isShared ? { cx: 0, cz: 0, half: 140 } : (ST.subjectAnchors.get(sid) || { cx: 0, cz: 0, half: 90 });
      const angle = (idx * 2.39996) % (Math.PI * 2);
      const isRoot = n.entity_type === 'Self' || n.entity_type === 'Person';
      if (next === 'all') {
        const r = isRoot ? 6 : (isShared ? (45 + (idx % 5) * 20) : (24 + (idx % 4) * 14));
        n.x = anc.cx + Math.cos(angle) * r;
        n.z = anc.cz + Math.sin(angle) * r;
        n.y = getLayerYForMode(n.layer) + (Math.random() - 0.5) * 14;
      } else if (sid === next || ST.projectedIds.has(n.node_id)) {
        const r = isRoot ? 10 : (88 + (idx % 5) * 40);
        n.x = Math.cos(angle) * r;
        n.z = Math.sin(angle) * r;
        n.y = getLayerYForMode(n.layer) + (Math.random() - 0.5) * 16;
      }
      n.vx = n.vy = n.vz = 0;
    });
    ST.rotX = 0.30;
    ST.rotY = -0.52;
    ST.targetPanX = 0;
    ST.targetPanY = 0;
    ST.targetZoom = next === 'all' ? 0.86 : 1.04;
    renderSubjectBar();
    updateTopCounters();
    renderDrawerContent();
  }

  function savePinnedSubjects() {
    try { localStorage.setItem('o3d_pinned_subjects', JSON.stringify(ST.pinnedSubjects.slice(0, 3))); } catch {}
  }

  function classifySubjectGroup(s) {
    const r = String(s.relation_to_self || '').toUpperCase();
    if (['REPORTS_TO', 'COLLABORATES_WITH', 'BELONGS_TO', 'OWNS', 'STAKEHOLDER_OF', 'MENTOR_OF', 'MANAGES'].includes(r)) {
      return { key: 'work', label: '工作协作' };
    }
    if (['FAMILY_OF', 'SPOUSE_OF', 'PARENT_OF', 'CHILD_OF'].includes(r)) {
      return { key: 'family', label: '家人亲属' };
    }
    if (['FRIEND', 'DRINKING_BUDDY', 'CLASSMATE_OF', 'LIKES', 'PARTNER'].includes(r)) {
      return { key: 'social', label: '朋友与生活' };
    }
    return { key: 'other', label: '其他人物' };
  }

  window._o3dSwitchSubject = sid => {
    ST.subPickerOpen = false;
    const pop = document.getElementById('o3d-sub-pop');
    if (pop) pop.classList.remove('open');
    switchSubject(sid);
  };

  window._o3dToggleSubPicker = ev => {
    if (ev) ev.stopPropagation();
    ST.subPickerOpen = !ST.subPickerOpen;
    const pop = document.getElementById('o3d-sub-pop');
    if (pop) pop.classList.toggle('open', ST.subPickerOpen);
    if (ST.subPickerOpen) {
      renderSubPickerList();
      setTimeout(() => document.getElementById('o3d-sub-search')?.focus(), 20);
    }
  };

  window._o3dTogglePinSub = (ev, sid) => {
    if (ev) ev.stopPropagation();
    const idx = ST.pinnedSubjects.indexOf(sid);
    if (idx >= 0) {
      ST.pinnedSubjects.splice(idx, 1);
    } else {
      if (ST.pinnedSubjects.length >= 3) ST.pinnedSubjects.shift();
      ST.pinnedSubjects.push(sid);
    }
    savePinnedSubjects();
    renderSubjectBar();
    renderSubPickerList();
  };

  function renderSubPickerList() {
    const listEl = document.getElementById('o3d-sub-pop-list');
    if (!listEl) return;
    const q = (ST.subPickerQuery || '').trim().toLowerCase();
    const others = (ST.subjects || []).filter(s => !s.is_self && s.subject_id !== ST.selfSubjectId);
    const filtered = others.filter(s => {
      if (!q) return true;
      const hay = `${s.canonical_name || ''} ${(s.aliases || []).join(' ')} ${s.relation_to_self || ''} ${s.summary_md || ''}`.toLowerCase();
      return hay.includes(q);
    });
    if (!filtered.length) {
      listEl.innerHTML = `<div style="padding:18px 10px;text-align:center;color:#64748b;font-size:12px">${others.length ? '未匹配到相关人物' : '暂无关联人物'}</div>`;
      return;
    }
    const order = ['work', 'family', 'social', 'other'];
    const groups = new Map();
    for (const s of filtered) {
      const g = classifySubjectGroup(s);
      if (!groups.has(g.key)) groups.set(g.key, { label: g.label, items: [] });
      groups.get(g.key).items.push(s);
    }
    const html = [];
    for (const gk of order) {
      const grp = groups.get(gk);
      if (!grp || !grp.items.length) continue;
      html.push(`<div class="o3d-sp-grp">${esc(grp.label)} <span>${grp.items.length}</span></div>`);
      for (const s of grp.items) {
        const active = ST.activeSubject === s.subject_id;
        const pinned = ST.pinnedSubjects.includes(s.subject_id);
        const alias0 = (s.aliases || [])[0] ? ` (${s.aliases[0]})` : '';
        const pCnt = s.projected_shared_count || 0;
        const cntTxt = `${s.total_nodes || 0}${pCnt ? '+' + pCnt : ''}`;
        html.push(`
          <div class="o3d-sp-row ${active ? 'on' : ''}" onclick="window._o3dSwitchSubject('${esc(s.subject_id)}')">
            <span class="o3d-sp-dot ${active ? 'on' : ''}"></span>
            <div class="o3d-sp-main">
              <div class="o3d-sp-name">${esc(s.canonical_name)}<span class="o3d-sp-al">${esc(alias0)}</span></div>
              ${s.relation_to_self ? `<span class="o3d-sp-rel">${esc(s.relation_to_self)}</span>` : ''}
            </div>
            <span class="o3d-sub-cnt">${cntTxt}</span>
            <button class="o3d-sp-star ${pinned ? 'on' : ''}" title="${pinned ? '取消置顶到快捷栏' : '星标置顶到快捷栏（最多3人）'}" onclick="window._o3dTogglePinSub(event,'${esc(s.subject_id)}')">${pinned ? '★' : '☆'}</button>
          </div>`);
      }
    }
    listEl.innerHTML = html.join('');
  }

  function renderSubjectBar() {
    const bar = document.getElementById('o3d-subject-bar');
    if (!bar) return;
    const subs = ST.subjects || [];
    const totalAll = ST.raw?.stats?.total_nodes || ST.nodes.length;
    const sharedTotal = ST.raw?.shared_stats?.total || 0;
    const selfSub = subs.find(s => s.is_self || s.subject_id === ST.selfSubjectId);
    const others = subs.filter(s => s !== selfSub);

    const pills = [
      `<button class="o3d-sub-pill ${ST.activeSubject === 'all' ? 'on' : ''}" onclick="window._o3dSwitchSubject('all')" title="以我为中心放射展示所有人物的三层本体及共享公区">✦ 全部全景 <span class="o3d-sub-cnt">${subs.length}人/${totalAll}</span></button>`,
    ];
    if (sharedTotal > 0) {
      pills.push(`<button class="o3d-sub-pill ${ST.activeSubject === 'shared' ? 'on' : ''}" onclick="window._o3dSwitchSubject('shared')" title="查看所有多人共用的业务/行业/经验唯一数据源">🌐 共享公区 <span class="o3d-sub-cnt">${sharedTotal}</span></button>`);
    }
    if (selfSub) {
      const pCnt = selfSub.projected_shared_count || 0;
      const active = ST.activeSubject === selfSub.subject_id;
      pills.push(`<button class="o3d-sub-pill is-self ${active ? 'on' : ''}" onclick="window._o3dSwitchSubject('${esc(selfSub.subject_id)}')" title="${esc(selfSub.canonical_name)} 的个人三层本体">★ 我 <span class="o3d-sub-cnt">${selfSub.total_nodes || 0}${pCnt ? '+' + pCnt : ''}</span></button>`);
    }

    // 仅展示用户星标置顶的常用人物（最多 3 人）
    const pinnedObjs = ST.pinnedSubjects
      .map(id => others.find(s => s.subject_id === id))
      .filter(Boolean);
    for (const s of pinnedObjs) {
      const pCnt = s.projected_shared_count || 0;
      const active = ST.activeSubject === s.subject_id;
      pills.push(`<button class="o3d-sub-pill ${active ? 'on' : ''}" onclick="window._o3dSwitchSubject('${esc(s.subject_id)}')" title="已置顶 · ${esc(s.canonical_name)}">${esc(s.canonical_name)} <span class="o3d-sub-cnt">${s.total_nodes || 0}${pCnt ? '+' + pCnt : ''}</span></button>`);
    }

    // 人物选择器按钮（若当前选中的是未置顶人物，直接高亮显示该人物）
    const activeOther = others.find(s => s.subject_id === ST.activeSubject && !ST.pinnedSubjects.includes(s.subject_id));
    if (others.length > 0) {
      pills.push('<span class="o3d-sub-sep"></span>');
      if (activeOther) {
        const pCnt = activeOther.projected_shared_count || 0;
        pills.push(`<button class="o3d-sub-pill on" onclick="window._o3dToggleSubPicker(event)" title="点击切换其他人物">👤 ${esc(activeOther.canonical_name)} <span class="o3d-sub-cnt">${activeOther.total_nodes || 0}${pCnt ? '+' + pCnt : ''}</span> <span style="opacity:.85;font-size:10px">▾</span></button>`);
      } else {
        pills.push(`<button class="o3d-sub-pill" onclick="window._o3dToggleSubPicker(event)" title="按关系分组或搜索切换任意人物的三层本体">👤 人物视图 <span class="o3d-sub-cnt">${others.length}</span> <span style="opacity:.7;font-size:10px">▾</span></button>`);
      }
    }

    bar.innerHTML = pills.join('');
    if (ST.subPickerOpen) renderSubPickerList();
  }

  function updateTopCounters() {
    const el = document.getElementById('o3d-stats');
    const st = ST.raw?.stats || {};
    if (el) {
      if (ST.activeSubject === 'all') {
        el.textContent = `${ST.subjects.length} 主体 · ${st.total_nodes || 0} 节点 · ${st.total_links || 0} 边`;
      } else if (ST.activeSubject === 'shared') {
        el.textContent = `共享公区 · ${st.shared_nodes || 0} 唯一节点`;
      } else {
        const sub = ST.subjects.find(s => s.subject_id === ST.activeSubject);
        const ownN = ST.nodes.filter(n => getNodeSubjectId(n) === ST.activeSubject).length;
        const projN = ST.projectedIds.size;
        el.textContent = `${sub?.canonical_name || ST.activeSubject} · ${ownN} 私有${projN ? ' + ' + projN + ' 共享投影' : ''}`;
      }
    }
    const eb = document.getElementById('o3d-evolve-badge');
    if (eb) {
      const n = st.pending_proposals || 0;
      eb.textContent = n > 0 ? String(n) : '';
      eb.style.display = n > 0 ? 'inline-flex' : 'none';
    }
  }

  function renderDrawerContent() {
    const box = document.getElementById('o3d-drawer-body');
    if (!box) return;
    document.querySelectorAll('.o3d-dtab').forEach(t => t.classList.toggle('on', t.dataset.tab === ST.drawerTab));

    if (ST.drawerTab === 'inspect') {
      const n = ST.selectedId ? ST.nodeMap.get(ST.selectedId) : null;
      if (!n) {
        box.innerHTML = `<div style="padding:18px 6px;color:#94a3b8;font-size:12.5px;line-height:1.8">
          <div style="color:#f1f5f9;font-weight:600;margin-bottom:8px">点击画布中任意节点开始检视</div>
          <div>• 左键拖动空白：360° 自由旋转</div>
          <div>• 右键 / Shift+左键：平移视角</div>
          <div>• 拖动节点：自由定位并钉住坐标</div>
          <div>• Shift + 点击第二个节点：Neo4j 最短桥接光路</div>
          <div style="margin-top:14px;display:flex;flex-wrap:wrap;gap:6px">
            <button class="o3d-btn primary" onclick="window._o3dOpenCreateEntity()">+ 实体</button>
            <button class="o3d-btn ok" onclick="window._o3dOpenCreateExp()">+ 经验卡</button>
            <button class="o3d-btn" onclick="window._o3dOpenCreateLink()">+ 连线</button>
          </div></div>`;
        return;
      }
      const rels = ST.links.filter(l => l.source === n.node_id || l.target === n.node_id);
      const isExp = n.layer === 'experience';
      const isCand = n.entity_type === 'CandidateEntity' || (n.labels || []).includes('CandidateEntity');
      const curSid = getNodeSubjectId(n);
      const isSharedNode = curSid === 'shared';
      const subObj = ST.subjects.find(s => s.subject_id === curSid);
      const canDrill = !isSharedNode && ST.activeSubject !== curSid && Boolean(subObj);
      const subOpts = `<option value="shared" ${isSharedNode ? 'selected' : ''}>🌐 共享公区 (多人共用 · 唯一节点)</option>` + (ST.subjects || []).map(s =>
        `<option value="${esc(s.subject_id)}" ${s.subject_id === curSid ? 'selected' : ''}>${s.is_self ? '★ ' : ''}${esc(s.canonical_name)}</option>`
      ).join('');
      box.innerHTML = `
        <div class="o3d-sec">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px">
            <span class="o3d-tag" style="color:${nodeColor(n)};border-color:${nodeColor(n)}55;background:${nodeColor(n)}18">
              ${esc(n.layer)} · ${esc(isCand ? '候选:' + (n.proposed_type || '') : n.entity_type)}
            </span>
            <div style="display:flex;gap:4px">
              ${canDrill ? `<button class="o3d-ibtn" style="color:#38bdf8;border-color:rgba(56,189,248,0.4)" onclick="window._o3dSwitchSubject('${esc(curSid)}')">进三层</button>` : ''}
              <button class="o3d-ibtn" onclick="window._o3dTogglePin('${n.node_id}')">${n.pinned ? '松开' : '钉住'}</button>
              <button class="o3d-ibtn" onclick="window._o3dFlyTo('${n.node_id}')">聚焦</button>
            </div>
          </div>
          <div style="font-size:10.5px;color:#64748b;margin-top:5px;font-family:monospace">${esc(n.node_id)} · 主体: ${isSharedNode ? '🌐 共享公区 (唯一数据源)' : esc(subObj?.canonical_name || curSid)}</div>
        </div>
        <div class="o3d-sec">
          <label class="o3d-lbl">标准名称</label>
          <input id="o3d-ed-name" class="o3d-in" value="${esc(n.canonical_name || n.title || '')}">
          ${subOpts ? `
            <label class="o3d-lbl" style="margin-top:8px">归属人物主体 (subject_id)</label>
            <select id="o3d-ed-sub" class="o3d-in">${subOpts}</select>
          ` : ''}
          ${!isExp ? `
            <label class="o3d-lbl" style="margin-top:8px">别名池</label>
            <input id="o3d-ed-aliases" class="o3d-in" value="${esc((n.aliases || []).join(', '))}">
          ` : `
            <div style="margin-top:8px;font-size:11.5px;background:rgba(15,23,42,0.75);padding:9px;border-radius:8px;border:1px solid rgba(16,185,129,0.22);line-height:1.6;color:#cbd5e1">
              <div><b style="color:#34d399">When：</b>${esc(n.trigger_when || '')}</div>
              <div><b style="color:#34d399">Why：</b>${esc(n.reason_why || '-')}</div>
              <div><b style="color:#34d399">Boundary：</b>${esc(n.boundary || '-')}</div>
              <div><b style="color:#34d399">验证次数：</b>${n.verified_count || 1} 次</div>
            </div>
          `}
          <label class="o3d-lbl" style="margin-top:8px">${isExp ? '做法与避坑 (Do)' : '宽载荷档案 (summary_md)'}</label>
          <textarea id="o3d-ed-summary" class="o3d-in" rows="4">${esc(isExp ? (n.action_do || '') : (n.summary_md || ''))}</textarea>
          <div style="display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px;margin-top:8px">
            <div style="min-width:0"><label class="o3d-lbl">有效性</label>
              <select id="o3d-ed-val" class="o3d-in">
                <option value="ACTIVE" ${n.validity === 'ACTIVE' ? 'selected' : ''}>ACTIVE</option>
                <option value="SUPERSEDED" ${n.validity === 'SUPERSEDED' ? 'selected' : ''}>SUPERSEDED</option>
                <option value="ARCHIVED" ${n.validity === 'ARCHIVED' ? 'selected' : ''}>ARCHIVED</option>
              </select></div>
            <div style="min-width:0"><label class="o3d-lbl">刚性</label>
              <select id="o3d-ed-rig" class="o3d-in">
                <option value="SOFT" ${n.rigidity !== 'HARD' ? 'selected' : ''}>SOFT</option>
                <option value="HARD" ${n.rigidity === 'HARD' ? 'selected' : ''}>HARD 红线</option>
              </select></div>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:10px">
            <button class="o3d-btn primary" onclick="window._o3dSaveNode('${n.node_id}')">保存</button>
            ${isExp ? `
              <button class="o3d-btn ok" onclick="window._o3dVerifyExp('${n.node_id}')">验证 +1</button>
              <button class="o3d-btn warn" onclick="window._o3dPromoteExp('${n.node_id}')">反哺晋升</button>
            ` : `
              <button class="o3d-btn warn" onclick="window._o3dSupersedeNode('${n.node_id}')">版本替代</button>
              <button class="o3d-btn" onclick="window._o3dMergeNode('${n.node_id}')">合并</button>
            `}
            <button class="o3d-btn danger" onclick="window._o3dDeleteNode('${n.node_id}')">归档</button>
          </div>
        </div>
        <div class="o3d-sec">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <span class="o3d-lbl" style="margin:0">关系连线 (${rels.length})</span>
            <button class="o3d-ibtn" onclick="window._o3dOpenCreateLink('${n.node_id}')">+ 连线</button>
          </div>
          <div style="display:flex;flex-direction:column;gap:4px;max-height:190px;overflow-y:auto">
            ${rels.length ? rels.map(l => {
              const isOut = l.source === n.node_id;
              const oid = isOut ? l.target : l.source;
              const other = ST.nodeMap.get(oid);
              return `<div class="o3d-rel-row">
                <span style="cursor:pointer;flex:1" onclick="window._o3dFlyTo('${oid}')">
                  ${isOut ? '→' : '←'} <code style="color:#a5b4fc;background:rgba(99,102,241,0.14);border:none">${esc(l.rel_type)}</code> <b style="color:#e2e8f0">${esc(other?.canonical_name || oid)}</b>
                </span>
                <button class="o3d-ibtn" style="color:#fb7185" onclick="window._o3dDelLink('${l.source}','${l.rel_type}','${l.target}')">×</button>
              </div>`;
            }).join('') : '<div style="font-size:11px;color:#64748b">暂无连线</div>'}
          </div>
        </div>`;
      if (typeof window.enhanceSelect === 'function') {
        const subSel = document.getElementById('o3d-ed-sub');
        const valSel = document.getElementById('o3d-ed-val');
        const rigSel = document.getElementById('o3d-ed-rig');
        if (subSel) window.enhanceSelect(subSel, { searchable: false });
        if (valSel) window.enhanceSelect(valSel, { searchable: false });
        if (rigSel) window.enhanceSelect(rigSel, { searchable: false });
      }
    } else if (ST.drawerTab === 'evolve') {
      const props = ST.raw?.proposals || [];
      box.innerHTML = `
        <div class="o3d-sec">
          <div style="font-size:11.5px;color:#94a3b8;line-height:1.6;margin-bottom:8px">
            本体自生长遵循 5 条硬门禁；批准后 Neo4j 存量候选节点自动升级并在 3D 图谱中实时变色。
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px">
            <button class="o3d-btn primary" onclick="window._o3dOpenCreateEntity()">+ 实体</button>
            <button class="o3d-btn ok" onclick="window._o3dOpenCreateExp()">+ 经验卡</button>
            <button class="o3d-btn" onclick="window._o3dOpenProposal()">+ 进化提议</button>
          </div>
        </div>
        <div class="o3d-sec" style="display:flex;flex-direction:column;gap:8px">
          <div class="o3d-lbl">蓄水池提议 (${props.length})</div>
          ${props.length ? props.map(p => {
            const sc = (p.hit_sessions || []).length;
            const stCol = p.status === 'PENDING_APPROVAL' ? '#f59e0b' : (p.status === 'APPROVED' ? '#34d399' : (p.status === 'REJECTED' ? '#fb7185' : '#38bdf8'));
            return `<div class="o3d-card">
              <div style="display:flex;justify-content:space-between;align-items:center">
                <b style="color:#f1f5f9">${esc(p.proposed_name)} <span style="font-size:10px;color:#94a3b8">${esc(p.layer)}·${esc(p.kind)}</span></b>
                <span style="font-size:10px;font-weight:700;color:${stCol}">${esc(p.status)}</span>
              </div>
              <div style="font-size:11px;color:#cbd5e1;margin:4px 0">${esc(p.description || '')}</div>
              <div style="font-size:10.5px;color:#64748b">会话 ${sc}/3 · 实例 ${p.instance_count || 0}/5 · ${esc(p.risk_level || 'L2')}</div>
              ${p.guardrail_notes ? `<div style="font-size:10.5px;color:#818cf8;margin-top:3px">${esc(p.guardrail_notes)}</div>` : ''}
              ${(p.status === 'INCUBATING' || p.status === 'PENDING_APPROVAL') ? `
                <div style="display:flex;gap:6px;margin-top:8px">
                  <button class="o3d-btn ok" onclick="window._o3dApproveProp('${p.proposal_id}')">✓ 批准转正</button>
                  <button class="o3d-btn danger" onclick="window._o3dRejectProp('${p.proposal_id}')">× 驳回</button>
                </div>` : ''}
            </div>`;
          }).join('') : '<div style="font-size:12px;color:#64748b">暂无提议</div>'}
        </div>`;
    } else if (ST.drawerTab === 'prune') {
      const schemas = ST.raw?.schemas || [];
      box.innerHTML = `
        <div class="o3d-sec">
          <div class="o3d-lbl">本体修剪与瘦身</div>
          <div style="font-size:11.5px;color:#94a3b8;margin-bottom:8px">归档已废弃（SUPERSEDED）旧决策并休眠长期零命中自生长类型。</div>
          <button class="o3d-btn warn" onclick="window._o3dRunPrune()">✂ 执行本体修剪</button>
        </div>
        <div class="o3d-sec">
          <div class="o3d-lbl">三层本体蓝图</div>
          ${schemas.map(s => `
            <div class="o3d-card" style="margin-bottom:6px">
              <div style="font-weight:600;font-size:12px;color:#f1f5f9">${esc(s.title || s.pack_key)}</div>
              <div style="font-size:10px;color:#94a3b8;margin-top:4px;line-height:1.7">${(s.allowed_labels || []).map(x => `<code style="background:rgba(148,163,184,0.12);color:#cbd5e1;border:none;margin-right:3px">${esc(x)}</code>`).join('')}</div>
            </div>`).join('')}
        </div>
        <div class="o3d-sec">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <span class="o3d-lbl" style="margin:0">演化审计时间线</span>
            <button class="o3d-ibtn" onclick="window._o3dLoadAudit()">刷新</button>
          </div>
          <div style="display:flex;flex-direction:column;gap:5px;margin-top:6px;max-height:240px;overflow-y:auto">
            ${ST.auditLogs.slice(0, 20).map(a => `
              <div class="o3d-card" style="padding:6px 8px;font-size:11px">
                <b style="color:#818cf8">${esc(a.op_type)}</b> <span style="color:#64748b;font-family:monospace">${esc(a.target_node_id)}</span>
                <div style="color:#94a3b8;margin-top:2px">${esc(a.reason || '')}</div>
              </div>`).join('') || '<div style="font-size:11px;color:#64748b">暂无记录</div>'}
          </div>
        </div>`;
    }
  }

  async function refreshGraph(isLiveSync = false) {
    try {
      const data = await api(`/api/ltm/graph?include_superseded=${ST.includeSuperseded}&include_archived=${ST.includeArchived}`);
      ingestGraphData(data, isLiveSync);
    } catch (e) {
      const b = document.getElementById('o3d-sync-badge');
      if (b) b.textContent = 'Neo4j 连接失败: ' + e.message;
    }
  }

  async function pollRevision() {
    if (document.hidden || _CURRENT_VIEW !== 'ontology3d') return;
    try {
      const r = await api('/api/ltm/graph/revision');
      if (r.revision !== ST.revision) await refreshGraph(true);
    } catch {}
  }

  // 导出交互函数
  window._o3dFlyTo = id => flyToNode(id);
  window._o3dTogglePin = id => { const n = ST.nodeMap.get(id); if (n) { n.pinned = !n.pinned; renderDrawerContent(); } };
  window._o3dCloseDrawer = () => closeDrawer();
  window._o3dSaveNode = async id => {
    try {
      const body = {
        canonical_name: document.getElementById('o3d-ed-name')?.value?.trim(),
        summary_md: document.getElementById('o3d-ed-summary')?.value,
        validity: document.getElementById('o3d-ed-val')?.value,
        rigidity: document.getElementById('o3d-ed-rig')?.value,
      };
      const subEl = document.getElementById('o3d-ed-sub');
      if (subEl && subEl.value) body.subject_id = subEl.value;
      const al = document.getElementById('o3d-ed-aliases');
      if (al) body.aliases = al.value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
      await api(`/api/ltm/entities/${id}`, { method: 'PATCH', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
      await refreshGraph(true);
    } catch (e) { alert('保存失败: ' + e.message); }
  };
  window._o3dDeleteNode = async id => {
    if (!(await modal({ title: '归档节点', message: '确定将该节点软归档（ARCHIVE）？', confirmText: '归档', danger: true }))) return;
    await api(`/api/ltm/entities/${id}`, { method: 'DELETE' });
    await refreshGraph(true);
  };
  window._o3dSupersedeNode = async id => {
    const n = ST.nodeMap.get(id);
    const val = await modal({
      title: `版本替代：${n?.canonical_name || id}`,
      html: `<div style="display:flex;flex-direction:column;gap:8px">
        <input id="m-sup-name" class="o3d-in" value="${esc((n?.canonical_name || '') + ' (v2)')}" placeholder="新版本名称">
        <textarea id="m-sup-sum" class="o3d-in" rows="3" placeholder="新版本内容"></textarea>
        <input id="m-sup-reason" class="o3d-in" placeholder="替代原因"></div>`,
      collect: () => ({ canonical_name: $('#m-sup-name').value.trim(), summary_md: $('#m-sup-sum').value.trim(), reason: $('#m-sup-reason').value.trim() }),
      confirmText: '执行替代',
    });
    if (!val?.canonical_name) return;
    await api('/api/ltm/entities/supersede', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ old_node_id: id, ...val }) });
    await refreshGraph(true);
  };
  window._o3dMergeNode = async id => {
    const opts = ST.nodes.filter(x => x.node_id !== id && x.layer !== 'experience')
      .map(x => `<option value="${esc(x.node_id)}">${esc(x.canonical_name)} (${esc(x.entity_type)})</option>`).join('');
    const target = await modal({ title: '合并重复实体', html: `<select id="m-merge-dst" class="o3d-min">${opts}</select>`, collect: () => $('#m-merge-dst').value, confirmText: '合并' });
    if (!target) return;
    await api('/api/ltm/entities/merge', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ source_id: id, target_id: target }) });
    ST.selectedId = target; await refreshGraph(true);
  };
  window._o3dVerifyExp = async id => {
    await api(`/api/ltm/experiences/${id}/verify`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ brief: '3D图谱确认有效' }) });
    await refreshGraph(true);
  };
  window._o3dPromoteExp = async id => {
    if (!(await modal({ title: '经验卡反哺晋升', message: '将该经验卡固化晋升为正式本体规则/画像偏好？', confirmText: '确认晋升' }))) return;
    await api(`/api/ltm/experiences/${id}/promote`, { method: 'POST' });
    await refreshGraph(true);
  };
  window._o3dApproveProp = async pid => { await api(`/api/ltm/proposals/${pid}/approve`, { method: 'POST' }); await refreshGraph(true); };
  window._o3dRejectProp = async pid => { await api(`/api/ltm/proposals/${pid}/reject`, { method: 'POST' }); await refreshGraph(true); };
  window._o3dRunPrune = async () => {
    if (!(await modal({ title: '执行本体修剪', message: '归档废弃决策节点并休眠冷门自生长类型？', confirmText: '修剪' }))) return;
    await api('/api/ltm/prune', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ archive_superseded: true, deprecate_cold_labels: true }) });
    await refreshGraph(true); await window._o3dLoadAudit();
  };
  window._o3dLoadAudit = async () => {
    try { ST.auditLogs = (await api('/api/ltm/audit?limit=30')).logs || []; if (ST.drawerTab === 'prune') renderDrawerContent(); } catch {}
  };
  window._o3dDelLink = async (s, rel, d) => {
    await api(`/api/ltm/relations?src_id=${encodeURIComponent(s)}&rel_type=${encodeURIComponent(rel)}&dst_id=${encodeURIComponent(d)}`, { method: 'DELETE' });
    await refreshGraph(true);
  };
  window._o3dSyncTypeOpts = layer => {
    const sel = document.getElementById('m-ce-type-sel');
    const custom = document.getElementById('m-ce-type-custom');
    if (!sel) return;
    const presets = {
      person: [
        ['Person', 'Person (人物档案)'],
        ['Health', 'Health (健康/医疗/过敏)'],
        ['Sports', 'Sports (体育/运动/健身)'],
        ['Education', 'Education (教育/学习/学历)'],
        ['Family', 'Family (家庭/亲属/伴侣)'],
        ['Diet', 'Diet (饮食/口味/忌口)'],
        ['Hobby', 'Hobby (兴趣/爱好/旅行)'],
        ['Finance', 'Finance (个人财务/理财)'],
        ['Lifestyle', 'Lifestyle (生活习惯/作息/出行)'],
        ['OrgGroup', 'OrgGroup (组织/部门/公司)'],
        ['Self', 'Self (用户本人)'],
        ['PersonTrait', 'PersonTrait (个人特质)'],
      ],
      business: [
        ['Project', 'Project (业务项目)'],
        ['BusinessRule', 'BusinessRule (公司红线/规则)'],
        ['BusinessLine', 'BusinessLine (业务线)'],
        ['BusinessSystem', 'BusinessSystem (业务系统)'],
        ['Decision', 'Decision (业务决策)'],
        ['Episode', 'Episode (关键事件)'],
        ['Commitment', 'Commitment (前瞻待办)'],
      ],
      domain: [
        ['DomainConcept', 'DomainConcept (行业概念)'],
        ['DomainRule', 'DomainRule (行业法规/基准)'],
        ['DomainStage', 'DomainStage (行业阶段)'],
      ],
    };
    const list = [...(presets[layer] || presets.business)];
    const seen = new Set(list.map(x => x[0]));
    for (const sc of (ST.raw?.schemas || [])) {
      if (sc.layer === layer) {
        for (const lb of (sc.allowed_labels || [])) {
          if (lb !== 'CandidateEntity' && !seen.has(lb)) { seen.add(lb); list.push([lb, `${lb} (已进化类型)`]); }
        }
      }
    }
    sel.innerHTML = list.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join('')
      + `<option value="__CUSTOM__">＋ 自定义新实体类型…</option>`;
    if (custom) custom.style.display = 'none';
  };

  function _getAllRelOptions() {
    const base = [
      ['RELATES_TO', 'RELATES_TO (通用关联)'],
      ['OWNS', 'OWNS (负责/拥有)'],
      ['STAKEHOLDER_OF', 'STAKEHOLDER_OF (干系人/审批)'],
      ['REPORTS_TO', 'REPORTS_TO (汇报给)'],
      ['COLLABORATES_WITH', 'COLLABORATES_WITH (协作)'],
      ['BELONGS_TO', 'BELONGS_TO (隶属于)'],
      ['PART_OF', 'PART_OF (归属项目/业务线)'],
      ['CONSTRAINED_BY', 'CONSTRAINED_BY (受规则约束)'],
      ['USES_SYSTEM', 'USES_SYSTEM (使用系统)'],
      ['EXTENDS', 'EXTENDS (继承/特化)'],
      ['IN_DOMAIN', 'IN_DOMAIN (所属行业)'],
      ['FOLLOWS_UP', 'FOLLOWS_UP (跟进待办)'],
      ['EXPERT_IN', 'EXPERT_IN (擅长领域)'],
      ['FAMILY_OF', 'FAMILY_OF (家庭亲属)'],
      ['ALLERGIC_TO', 'ALLERGIC_TO (过敏/禁忌)'],
      ['LIKES', 'LIKES (喜欢/偏好)'],
      ['DISLIKES', 'DISLIKES (厌恶/忌口)'],
      ['PRACTICES', 'PRACTICES (运动/习惯)'],
      ['STUDIED_AT', 'STUDIED_AT (教育背景)'],
      ['LIVES_IN', 'LIVES_IN (居住地)'],
    ];
    const seen = new Set(base.map(x => x[0]));
    for (const sc of (ST.raw?.schemas || [])) {
      for (const r of (sc.allowed_rels || [])) {
        if (!seen.has(r)) { seen.add(r); base.push([r, r]); }
      }
    }
    return base.map(([v, lbl]) => `<option value="${esc(v)}">${esc(lbl)}</option>`).join('')
      + `<option value="__CUSTOM__">＋ 自定义新关系…</option>`;
  }

  window._o3dOpenCreateEntity = async () => {
    const defaultSub = ST.activeSubject !== 'all' ? ST.activeSubject : ST.selfSubjectId;
    const subOpts = `<option value="shared" ${defaultSub === 'shared' ? 'selected' : ''}>🌐 共享公区 (多人共用业务/行业)</option>` + ((ST.subjects || []).map(s =>
      `<option value="${esc(s.subject_id)}" ${s.subject_id === defaultSub ? 'selected' : ''}>${s.is_self ? '★ ' : ''}${esc(s.canonical_name)}</option>`
    ).join('') || `<option value="${esc(ST.selfSubjectId)}">★ 我</option>`);
    const nodeOpts = `<option value="">（暂不连线）</option>` + ST.nodes.map(x =>
      `<option value="${esc(x.node_id)}">${esc(x.canonical_name || x.title)} (${esc(x.entity_type || x.layer)})</option>`
    ).join('');
    const relOpts = _getAllRelOptions();
    const val = await modal({
      title: '新建本体实体',
      html: `<div style="display:flex;flex-direction:column;gap:8px">
        <div style="font-size:11px;color:var(--dim)">归属人物主体（新建 Person 类型时会自动成为独立三层主体）</div>
        <select id="m-ce-subject" class="o3d-min">${subOpts}</select>
        <select id="m-ce-layer" class="o3d-min" onchange="window._o3dSyncTypeOpts(this.value)"><option value="person">用户画像与生活 (person)</option><option value="business" selected>公司业务 (business)</option><option value="domain">行业领域 (domain)</option></select>
        <select id="m-ce-type-sel" class="o3d-min" onchange="document.getElementById('m-ce-type-custom').style.display=this.value==='__CUSTOM__'?'block':'none'">
          <option value="Project">Project (业务项目)</option>
          <option value="BusinessRule">BusinessRule (公司红线/规则)</option>
          <option value="BusinessLine">BusinessLine (业务线)</option>
          <option value="BusinessSystem">BusinessSystem (业务系统)</option>
          <option value="Decision">Decision (业务决策)</option>
          <option value="Episode">Episode (关键事件)</option>
          <option value="Commitment">Commitment (前瞻待办)</option>
          <option value="__CUSTOM__">＋ 自定义新实体类型…</option>
        </select>
        <input id="m-ce-type-custom" class="o3d-min" style="display:none" placeholder="输入自定义新实体类型名（自动进入自进化蓄水池）">
        <input id="m-ce-name" class="o3d-min" placeholder="标准名称（必填）">
        <input id="m-ce-aliases" class="o3d-min" placeholder="别名（逗号分隔，可选）">
        <textarea id="m-ce-sum" class="o3d-min" rows="3" placeholder="宽载荷描述（自然语言细节）"></textarea>
        <div style="border-top:1px solid var(--line);padding-top:8px;margin-top:2px;display:flex;flex-direction:column;gap:6px">
          <div style="font-size:11.5px;color:var(--dim);font-weight:600">关联到已有节点（可选）</div>
          <select id="m-ce-target" class="o3d-min">${nodeOpts}</select>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px">
            <select id="m-ce-rel-sel" class="o3d-min" onchange="document.getElementById('m-ce-rel-custom').style.display=this.value==='__CUSTOM__'?'block':'none'">${relOpts}</select>
            <select id="m-ce-dir" class="o3d-min">
              <option value="out">新节点 ──► 目标节点</option>
              <option value="in">目标节点 ──► 新节点</option>
            </select>
          </div>
          <input id="m-ce-rel-custom" class="o3d-min" style="display:none" placeholder="输入自定义新关系名（如 GUARANTEES 或 担保）">
        </div>
      </div>`,
      collect: m => {
        const tySel = m.querySelector('#m-ce-type-sel').value;
        const tyCustom = m.querySelector('#m-ce-type-custom').value.trim();
        const relSel = m.querySelector('#m-ce-rel-sel').value;
        const relCustom = m.querySelector('#m-ce-rel-custom').value.trim();
        const entityType = tySel === '__CUSTOM__' ? (tyCustom || 'CustomEntity') : tySel;
        return {
          subject_id: entityType === 'Person' || entityType === 'Self' ? '' : (m.querySelector('#m-ce-subject')?.value || ''),
          layer: m.querySelector('#m-ce-layer').value,
          entity_type: entityType,
          canonical_name: m.querySelector('#m-ce-name').value.trim(),
          aliases: m.querySelector('#m-ce-aliases').value.split(/[,，]/).map(s => s.trim()).filter(Boolean),
          summary_md: m.querySelector('#m-ce-sum').value.trim(),
          target_id: m.querySelector('#m-ce-target').value,
          rel_type: relSel === '__CUSTOM__' ? (relCustom || 'RELATES_TO') : relSel,
          direction: m.querySelector('#m-ce-dir').value,
        };
      },
      confirmText: '创建',
    });
    if (!val) return;
    if (!val.canonical_name) { toastQuick('请填写标准名称', false); return; }
    try {
      const scopeMap = { person: 'user:default', business: 'business:default', domain: 'domain:construction_labor' };
      const res = await api('/api/ltm/entities', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          layer: val.layer, entity_type: val.entity_type, canonical_name: val.canonical_name,
          aliases: val.aliases, summary_md: val.summary_md,
          scope_id: scopeMap[val.layer] || 'business:default',
          subject_id: val.subject_id,
        }),
      });
      const newId = res?.node?.node_id;
      let linkMsg = '';
      if (newId && val.target_id && val.target_id !== newId) {
        const srcId = val.direction === 'in' ? val.target_id : newId;
        const dstId = val.direction === 'in' ? newId : val.target_id;
        await api('/api/ltm/remember', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({
            kind: 'relation', layer: val.layer, name: srcId,
            relations: [{ target: dstId, rel_type: val.rel_type, direction: 'out', reason: '前端新建节点关联' }],
          }),
        });
        linkMsg = ` 并建立关系 ${val.rel_type}`;
      }
      await refreshGraph(true);
      if (newId) flyToNode(newId);
      toastQuick(`已创建节点「${val.canonical_name}」${linkMsg}`, true);
    } catch (e) { toastQuick('创建失败: ' + e.message, false); }
  };
  window._o3dOpenCreateExp = async () => {
    const cands = ST.nodes.filter(x => x.layer !== 'experience');
    const anchorHtml = cands.length
      ? cands.map(x => `<label class="o3d-anchor-opt"><input type="checkbox" value="${esc(x.node_id)}"><span>${esc(x.canonical_name)}</span><span class="o3d-anchor-ty">${esc(x.entity_type || x.layer || '')}</span></label>`).join('')
      : '<div style="font-size:12px;color:var(--dim);padding:6px">暂无可关联实体节点</div>';
    const val = await modal({
      title: '新建经验记忆卡',
      html: `<div style="display:flex;flex-direction:column;gap:8px">
        <input id="m-ex-title" class="o3d-min" placeholder="标题">
        <input id="m-ex-when" class="o3d-min" placeholder="When（触发情境）">
        <textarea id="m-ex-do" class="o3d-min" rows="2" placeholder="Do（做法与避坑）"></textarea>
        <input id="m-ex-why" class="o3d-min" placeholder="Why（原因）">
        <div style="font-size:11.5px;color:var(--dim);margin-top:2px">关联实体锚点（可多选）</div>
        <div id="m-ex-anchors" class="o3d-anchor-picker">${anchorHtml}</div></div>`,
      collect: m => ({
        title: m.querySelector('#m-ex-title').value.trim(),
        trigger_when: m.querySelector('#m-ex-when').value.trim(),
        action_do: m.querySelector('#m-ex-do').value.trim(),
        reason_why: m.querySelector('#m-ex-why').value.trim(),
        anchor_ids: Array.from(m.querySelectorAll('#m-ex-anchors input:checked')).map(o => o.value),
      }),
      confirmText: '创建',
    });
    if (!val?.title) return;
    await api('/api/ltm/experiences', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(val) });
    await refreshGraph(true);
  };
  window._o3dOpenCreateLink = async (preSrc = '') => {
    if (ST.nodes.length < 2) { toastQuick('至少需要 2 个节点才能连线', false); return; }
    const defaultSrc = preSrc || ST.nodes[0].node_id;
    const defaultDst = (ST.nodes.find(x => x.node_id !== defaultSrc) || ST.nodes[0]).node_id;
    const mkOpts = selId => ST.nodes.map(x => `<option value="${esc(x.node_id)}" ${x.node_id === selId ? 'selected' : ''}>${esc(x.canonical_name || x.title)} (${esc(x.entity_type || x.layer)})</option>`).join('');
    const relOpts = _getAllRelOptions();
    const val = await modal({
      title: '新建关系边',
      html: `<div style="display:flex;flex-direction:column;gap:8px">
        <div style="font-size:11.5px;color:var(--dim)">起点节点</div>
        <select id="m-lk-src" class="o3d-min">${mkOpts(defaultSrc)}</select>
        <div style="font-size:11.5px;color:var(--dim)">关系类型</div>
        <select id="m-lk-rel-sel" class="o3d-min" onchange="document.getElementById('m-lk-rel-custom').style.display=this.value==='__CUSTOM__'?'block':'none'">${relOpts}</select>
        <input id="m-lk-rel-custom" class="o3d-min" style="display:none" placeholder="输入自定义新关系名（自动进入自进化蓄水池）">
        <div style="font-size:11.5px;color:var(--dim)">终点节点</div>
        <select id="m-lk-dst" class="o3d-min">${mkOpts(defaultDst)}</select>
        <input id="m-lk-reason" class="o3d-min" placeholder="关系说明（可选）"></div>`,
      collect: m => {
        const rs = m.querySelector('#m-lk-rel-sel').value;
        const rc = m.querySelector('#m-lk-rel-custom').value.trim();
        return {
          src_id: m.querySelector('#m-lk-src').value,
          rel_type: rs === '__CUSTOM__' ? (rc || 'RELATES_TO') : rs,
          dst_id: m.querySelector('#m-lk-dst').value,
          reason: m.querySelector('#m-lk-reason').value.trim(),
        };
      },
      confirmText: '连线',
    });
    if (!val) return;
    if (val.src_id === val.dst_id) { toastQuick('起点和终点不能是同一个节点', false); return; }
    try {
      const srcNode = ST.nodeMap.get(val.src_id);
      const res = await api('/api/ltm/remember', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          kind: 'relation', layer: srcNode?.layer || 'business', name: val.src_id,
          relations: [{ target: val.dst_id, rel_type: val.rel_type, direction: 'out', reason: val.reason }],
        }),
      });
      await refreshGraph(true);
      const st = res?.linked?.[0]?.status;
      toastQuick(st === 'INCUBATING_REL' ? `已连线并提交新关系「${val.rel_type}」进蓄水池` : `已建立关系「${val.rel_type}」`, true);
    } catch (e) { toastQuick('连线失败: ' + e.message, false); }
  };
  window._o3dOpenProposal = async () => {
    const val = await modal({
      title: '发起本体自生长提议',
      html: `<div style="display:flex;flex-direction:column;gap:8px">
        <select id="m-pr-layer" class="o3d-min"><option value="business" selected>业务本体</option><option value="person">画像本体</option><option value="domain">行业本体</option></select>
        <select id="m-pr-kind" class="o3d-min"><option value="NODE_LABEL">新增实体类型</option><option value="REL_TYPE">新增关系类型</option></select>
        <input id="m-pr-name" class="o3d-min" placeholder="提议名称">
        <textarea id="m-pr-desc" class="o3d-min" rows="2" placeholder="独立价值说明"></textarea></div>`,
      collect: () => ({ layer: $('#m-pr-layer').value, kind: $('#m-pr-kind').value, proposed_name: $('#m-pr-name').value.trim(), description: $('#m-pr-desc').value.trim() }),
      confirmText: '提交评估',
    });
    if (!val?.proposed_name) return;
    await api('/api/ltm/proposals', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(val) });
    await refreshGraph(true);
  };

  window.stopOntology3D = function () {
    if (ST.rafId) { cancelAnimationFrame(ST.rafId); ST.rafId = null; }
    if (ST.pollTimer) { clearInterval(ST.pollTimer); ST.pollTimer = null; }
  };

  window.renderOntology3DView = async function () {
    window.stopOntology3D();
    page.innerHTML = `
      <style>
        .o3d-stage{position:relative;width:100%;height:calc(100vh - 88px);min-height:600px;border-radius:16px;overflow:hidden;border:1px solid rgba(148,163,184,0.16);background:#050811;box-shadow:var(--shadow-lg)}
        #o3d-canvas{width:100%;height:100%;display:block}
        .o3d-glass{background:rgba(10,15,28,0.76);backdrop-filter:blur(18px) saturate(1.4);-webkit-backdrop-filter:blur(18px) saturate(1.4);border:1px solid rgba(148,163,184,0.16);box-shadow:0 10px 30px rgba(0,0,0,0.42)}
        .o3d-top-left{position:absolute;top:14px;left:14px;display:flex;align-items:center;gap:8px;padding:6px 10px;border-radius:12px;z-index:8;flex-wrap:wrap;max-width:calc(100% - 310px)}
        .o3d-subject-bar{position:absolute;top:64px;left:14px;display:flex;align-items:center;gap:5px;padding:5px 8px;border-radius:11px;z-index:8;max-width:calc(100% - 370px);flex-wrap:nowrap}
        .o3d-sub-sep{width:1px;height:16px;background:rgba(148,163,184,0.22);margin:0 2px;flex-shrink:0}
        .o3d-sub-pill{display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border-radius:999px;border:1px solid rgba(148,163,184,0.18);background:rgba(15,23,42,0.68);color:#cbd5e1;font-size:11.5px;font-weight:600;cursor:pointer;white-space:nowrap;transition:all .16s}
        .o3d-sub-pill:hover{border-color:#38bdf8;color:#fff;background:rgba(56,189,248,0.16)}
        .o3d-sub-pill.on{background:linear-gradient(135deg,rgba(14,165,233,0.85),rgba(99,102,241,0.88));border-color:rgba(125,211,252,0.7);color:#fff;box-shadow:0 2px 12px rgba(56,189,248,0.35)}
        .o3d-sub-pill.is-self:not(.on){border-color:rgba(56,189,248,0.38);color:#bae6fd}
        .o3d-sub-cnt{font-size:10px;font-family:"JetBrains Mono",monospace;opacity:0.78;padding:0 4px;border-radius:999px;background:rgba(0,0,0,0.22)}
        .o3d-sub-pop{position:absolute;top:110px;left:14px;width:320px;max-height:390px;border-radius:13px;display:none;flex-direction:column;overflow:hidden;z-index:12}
        .o3d-sub-pop.open{display:flex}
        .o3d-sub-pop-hd{padding:9px 10px;border-bottom:1px solid rgba(148,163,184,0.14);display:flex;align-items:center;gap:6px}
        .o3d-sub-pop-list{flex:1;overflow-y:auto;padding:6px 8px 9px}
        .o3d-sp-grp{display:flex;align-items:center;justify-content:space-between;padding:7px 6px 4px;font-size:10.5px;font-weight:700;color:#64748b;letter-spacing:.04em}
        .o3d-sp-grp span{font-family:"JetBrains Mono",monospace;opacity:.8}
        .o3d-sp-row{display:flex;align-items:center;gap:8px;padding:7px 8px;border-radius:9px;cursor:pointer;transition:background .14s}
        .o3d-sp-row:hover{background:rgba(56,189,248,0.12)}
        .o3d-sp-row.on{background:rgba(99,102,241,0.22);border:1px solid rgba(129,140,248,0.35)}
        .o3d-sp-dot{width:6px;height:6px;border-radius:50%;background:rgba(148,163,184,0.35);flex-shrink:0}
        .o3d-sp-dot.on{background:#38bdf8;box-shadow:0 0 8px #38bdf8}
        .o3d-sp-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
        .o3d-sp-name{font-size:12.5px;font-weight:600;color:#f1f5f9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
        .o3d-sp-al{font-size:11px;font-weight:400;color:#94a3b8}
        .o3d-sp-rel{font-size:10px;font-family:"JetBrains Mono",monospace;color:#38bdf8;opacity:.85}
        .o3d-sp-star{border:none;background:none;color:#64748b;font-size:13px;cursor:pointer;padding:2px 4px;border-radius:6px;line-height:1}
        .o3d-sp-star:hover{color:#fbbf24;background:rgba(251,191,36,0.12)}
        .o3d-sp-star.on{color:#fbbf24}
        .o3d-top-right{position:absolute;top:14px;right:14px;display:flex;align-items:center;gap:6px;padding:5px 8px;border-radius:12px;z-index:8}
        .o3d-search{width:168px;padding:5px 10px;border-radius:8px;border:1px solid rgba(148,163,184,0.18);background:rgba(15,23,42,0.72);color:#f1f5f9;font:inherit;font-size:12px;outline:none;transition:border-color .18s}
        .o3d-search:focus{border-color:#818cf8;width:210px}
        .o3d-search::placeholder{color:#64748b}
        .o3d-seg{display:inline-flex;padding:2px;border-radius:9px;background:rgba(15,23,42,0.85);border:1px solid rgba(148,163,184,0.14)}
        .o3d-seg button{padding:4px 10px;border:none;border-radius:7px;background:none;color:#94a3b8;font-size:11.5px;font-weight:600;cursor:pointer;transition:all .16s}
        .o3d-seg button.on{background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;box-shadow:0 2px 10px rgba(99,102,241,0.4)}
        .o3d-seg button:hover:not(.on){color:#e2e8f0}
        .o3d-flt{display:inline-flex;align-items:center;gap:4px;padding:4px 8px;border-radius:8px;border:1px solid transparent;background:rgba(15,23,42,0.55);color:#64748b;font-size:11px;font-weight:600;cursor:pointer;user-select:none;transition:all .16s}
        .o3d-flt.on{color:#e2e8f0;border-color:rgba(148,163,184,0.22);background:rgba(30,41,59,0.72)}
        .o3d-dot{width:7px;height:7px;border-radius:50%;display:inline-block}
        .o3d-top-btn{position:relative;display:inline-flex;align-items:center;gap:5px;padding:5px 11px;border-radius:8px;border:1px solid rgba(148,163,184,0.16);background:rgba(15,23,42,0.68);color:#cbd5e1;font-size:12px;font-weight:600;cursor:pointer;transition:all .16s}
        .o3d-top-btn:hover{border-color:#818cf8;color:#fff;background:rgba(99,102,241,0.22)}
        .o3d-badge-cnt{display:none;align-items:center;justify-content:center;min-width:16px;height:16px;padding:0 4px;border-radius:999px;background:#f43f5e;color:#fff;font-size:10px;font-weight:700}
        .o3d-dock{position:absolute;left:50%;bottom:16px;transform:translateX(-50%);display:flex;align-items:center;gap:4px;padding:5px 8px;border-radius:999px;z-index:8;white-space:nowrap}
        .o3d-dock button{padding:5px 11px;border-radius:999px;border:none;background:transparent;color:#cbd5e1;font-size:11.5px;font-weight:500;cursor:pointer;white-space:nowrap;transition:all .16s}
        .o3d-dock button:hover{background:rgba(148,163,184,0.14);color:#fff}
        .o3d-dock button.on{background:rgba(99,102,241,0.28);color:#c7d2fe}
        .o3d-dock .sep{width:1px;height:16px;background:rgba(148,163,184,0.18);margin:0 3px}
        .o3d-pop{position:absolute;left:50%;bottom:62px;transform:translateX(-50%);display:none;flex-direction:column;gap:9px;width:270px;padding:12px 14px;border-radius:12px;z-index:9;color:#cbd5e1;font-size:11.5px}
        .o3d-pop.open{display:flex}
        .o3d-pop label{display:flex;align-items:center;justify-content:space-between;gap:10px}
        .o3d-pop input[type=range]{width:125px;accent-color:#818cf8}
        .o3d-sync{position:absolute;left:16px;bottom:16px;display:inline-flex;align-items:center;gap:7px;padding:5px 11px;border-radius:999px;color:#94a3b8;font-size:11px;font-family:"JetBrains Mono",monospace;z-index:7;transition:all .3s}
        .o3d-sync.flash{color:#6ee7b7;border-color:rgba(16,185,129,0.5);background:rgba(6,78,59,0.55)}
        .o3d-live-dot{width:7px;height:7px;border-radius:50%;background:#10b981;box-shadow:0 0 8px #10b981}
        .o3d-bridge{position:absolute;top:66px;left:50%;transform:translateX(-50%);display:none;align-items:center;gap:10px;padding:6px 14px;border-radius:999px;background:rgba(8,47,73,0.9);border:1px solid rgba(34,211,238,0.45);color:#e0f2fe;font-size:11.5px;z-index:9}
        .o3d-tip{position:absolute;display:none;pointer-events:none;max-width:265px;padding:9px 11px;border-radius:10px;background:rgba(9,14,26,0.92);backdrop-filter:blur(12px);border:1px solid rgba(148,163,184,0.22);box-shadow:0 12px 30px rgba(0,0,0,0.55);z-index:10}
        .o3d-drawer{position:absolute;top:62px;right:14px;bottom:16px;width:336px;border-radius:14px;display:flex;flex-direction:column;overflow:hidden;z-index:9;transform:translateX(370px);opacity:0;pointer-events:none;transition:transform .24s var(--ease-out), opacity .2s}
        .o3d-drawer.open{transform:translateX(0);opacity:1;pointer-events:auto}
        .o3d-dtabs{display:flex;align-items:center;border-bottom:1px solid rgba(148,163,184,0.14);padding:0 6px}
        .o3d-dtab{flex:1;padding:10px 6px;border:none;background:none;color:#94a3b8;font-size:12px;font-weight:600;cursor:pointer;border-bottom:2px solid transparent}
        .o3d-dtab.on{color:#e2e8f0;border-bottom-color:#818cf8}
        .o3d-drawer-body{flex:1;overflow-y:auto;padding:12px;color:#e2e8f0}
        .o3d-sec{padding-bottom:11px;margin-bottom:11px;border-bottom:1px solid rgba(148,163,184,0.12)}
        .o3d-sec:last-child{border-bottom:none;margin-bottom:0}
        .o3d-lbl{display:block;font-size:10.5px;font-weight:650;color:#64748b;margin-bottom:4px;text-transform:uppercase;letter-spacing:.05em}
        .o3d-in{width:100%;padding:7px 9px;border-radius:8px;border:1px solid rgba(148,163,184,0.2);background:rgba(15,23,42,0.85);color:#f1f5f9;font:inherit;font-size:12px}
        .o3d-min{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--line-strong);background:var(--panel2);color:var(--fg);font:inherit;font-size:13px}
        .o3d-btn{padding:5px 11px;border-radius:8px;border:1px solid rgba(148,163,184,0.22);background:rgba(30,41,59,0.8);color:#e2e8f0;font-size:11.5px;font-weight:600;cursor:pointer}
        .o3d-btn:hover{border-color:#818cf8;color:#fff}
        .o3d-btn.primary{background:linear-gradient(135deg,#6366f1,#8b5cf6);border-color:transparent;color:#fff}
        .o3d-btn.ok{background:rgba(16,185,129,0.16);border-color:rgba(16,185,129,0.4);color:#34d399}
        .o3d-btn.warn{background:rgba(245,158,11,0.16);border-color:rgba(245,158,11,0.4);color:#fbbf24}
        .o3d-btn.danger{background:rgba(244,63,94,0.16);border-color:rgba(244,63,94,0.4);color:#fb7185}
        .o3d-ibtn{padding:3px 7px;border-radius:6px;border:1px solid rgba(148,163,184,0.18);background:rgba(15,23,42,0.7);color:#cbd5e1;font-size:10.5px;cursor:pointer}
        .o3d-ibtn:hover{border-color:#818cf8;color:#fff}
        .o3d-tag{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:600;border:1px solid transparent}
        .o3d-card{padding:9px;border-radius:9px;background:rgba(15,23,42,0.68);border:1px solid rgba(148,163,184,0.13)}
        .o3d-rel-row{display:flex;align-items:center;gap:6px;padding:5px 7px;background:rgba(15,23,42,0.65);border-radius:7px;font-size:11.5px}
        .o3d-drawer .ui-sel-btn{padding:6px 8px;font-size:12px;border-radius:8px;gap:6px;background:rgba(15,23,42,0.85);border-color:rgba(148,163,184,0.2);color:#f1f5f9}
        .o3d-drawer .ui-sel-btn:hover,.o3d-drawer .ui-sel.open .ui-sel-btn{background:rgba(30,41,59,0.92);border-color:#818cf8;color:#f8fafc}
        .o3d-drawer .ui-sel-ic{display:none}
        .o3d-anchor-picker{display:flex;flex-direction:column;gap:4px;max-height:150px;overflow-y:auto;padding:6px;border-radius:9px;border:1px solid var(--line-strong);background:var(--bg2)}
        .o3d-anchor-opt{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:7px;cursor:pointer;font-size:12.5px;color:var(--fg2);transition:background-color .14s}
        .o3d-anchor-opt:hover{background:var(--panel2);color:var(--fg)}
        .o3d-anchor-opt input{width:auto;flex-shrink:0;box-shadow:none;accent-color:var(--acc)}
        .o3d-anchor-ty{margin-left:auto;font-size:10.5px;padding:1px 6px;border-radius:5px;background:var(--panel);border:1px solid var(--line);color:var(--dim)}
      </style>

      <div class="o3d-stage">
        <canvas id="o3d-canvas"></canvas>

        <!-- 左上悬浮控制条（极简无丑陋原生 select） -->
        <div class="o3d-top-left o3d-glass">
          <input id="o3d-search" class="o3d-search" placeholder="搜索实体、别名、经验…" value="${esc(ST.searchQuery)}">
          <div class="o3d-seg" id="o3d-seg-layout">
            <button data-lym="planes" class="${ST.layout === 'planes' ? 'on' : ''}">分层架构</button>
            <button data-lym="force"  class="${ST.layout === 'force'  ? 'on' : ''}">星云力场</button>
            <button data-lym="sphere" class="${ST.layout === 'sphere' ? 'on' : ''}">球面拓扑</button>
          </div>
          <span class="o3d-flt ${ST.layers.person ? 'on' : ''}" data-ly="person"><i class="o3d-dot" style="background:#38bdf8"></i>画像</span>
          <span class="o3d-flt ${ST.layers.business ? 'on' : ''}" data-ly="business"><i class="o3d-dot" style="background:#8b5cf6"></i>业务</span>
          <span class="o3d-flt ${ST.layers.domain ? 'on' : ''}" data-ly="domain"><i class="o3d-dot" style="background:#f59e0b"></i>行业</span>
          <span class="o3d-flt ${ST.layers.experience ? 'on' : ''}" data-ly="experience"><i class="o3d-dot" style="background:#10b981"></i>经验</span>
          <span class="o3d-flt ${ST.layers.candidate ? 'on' : ''}" data-ly="candidate"><i class="o3d-dot" style="background:#f472b6"></i>候选</span>
        </div>

        <!-- 主体切换胶囊条（固定核心入口 + 星标置顶 + 可搜索分组人物选择器） -->
        <div id="o3d-subject-bar" class="o3d-subject-bar o3d-glass"></div>
        <div id="o3d-sub-pop" class="o3d-sub-pop o3d-glass" onclick="event.stopPropagation()">
          <div class="o3d-sub-pop-hd">
            <input id="o3d-sub-search" class="o3d-in" style="padding:6px 9px;font-size:12px" placeholder="搜索姓名、别名（如 狗瑞、三哥）、关系…">
          </div>
          <div id="o3d-sub-pop-list" class="o3d-sub-pop-list"></div>
        </div>

        <!-- 右上悬浮治理入口 -->
        <div class="o3d-top-right o3d-glass">
          <span id="o3d-stats" style="font-size:11px;color:#94a3b8;padding:0 4px;font-family:monospace"></span>
          <button class="o3d-top-btn" id="o3d-open-evolve">本体进化 <span id="o3d-evolve-badge" class="o3d-badge-cnt"></span></button>
          <button class="o3d-top-btn" id="o3d-open-prune">修剪审计</button>
          <button class="o3d-top-btn" style="background:rgba(99,102,241,0.28);border-color:rgba(129,140,248,0.45);color:#e0e7ff" onclick="window._o3dOpenCreateEntity()">+ 新增</button>
        </div>

        <!-- 左下角实时同步状态 -->
        <div id="o3d-sync-badge" class="o3d-sync o3d-glass"><span class="o3d-live-dot"></span>Neo4j 连接中…</div>

        <!-- 顶部居中桥接提示 -->
        <div id="o3d-bridge-bar" class="o3d-bridge"></div>
        <div id="o3d-tooltip" class="o3d-tip"></div>

        <!-- 底部居中极简悬浮 Dock -->
        <div class="o3d-dock o3d-glass">
          <button id="o3d-btn-reset" title="重置视角">重置视角</button>
          <button id="o3d-btn-rot" class="${ST.autoRotate ? 'on' : ''}">自动环绕</button>
          <button id="o3d-btn-phys" class="${ST.physicsRunning ? 'on' : ''}">物理引擎</button>
          <button id="o3d-btn-elbl" class="${ST.showEdgeLabels ? 'on' : ''}">边标签</button>
          <div class="sep"></div>
          <button id="o3d-btn-tuning">参数调节</button>
          <button id="o3d-btn-unpin">释放钉住</button>
        </div>

        <!-- 物理与过滤参数浮层（不占常驻空间） -->
        <div id="o3d-pop" class="o3d-pop o3d-glass">
          <label><span>节点斥力</span><input id="o3d-sl-rep" type="range" min="1500" max="11000" step="200" value="${ST.repulsion}"></label>
          <label><span>连线间距</span><input id="o3d-sl-dist" type="range" min="65" max="220" step="5" value="${ST.linkDist}"></label>
          <label><span>节点大小</span><input id="o3d-sl-size" type="range" min="0.6" max="1.6" step="0.1" value="${ST.nodeScale}"></label>
          <label style="cursor:pointer"><span>显示废弃决策 (SUPERSEDED)</span><input type="checkbox" id="o3d-chk-sup" ${ST.includeSuperseded ? 'checked' : ''}></label>
          <label style="cursor:pointer"><span>显示已归档 (ARCHIVED)</span><input type="checkbox" id="o3d-chk-arc" ${ST.includeArchived ? 'checked' : ''}></label>
        </div>

        <!-- 右侧可折叠玻璃抽屉（默认收起，释放 100% 3D 视野） -->
        <div id="o3d-drawer" class="o3d-drawer o3d-glass">
          <div class="o3d-dtabs">
            <button class="o3d-dtab on" data-tab="inspect">节点检视</button>
            <button class="o3d-dtab" data-tab="evolve">本体进化</button>
            <button class="o3d-dtab" data-tab="prune">修剪审计</button>
            <button class="o3d-ibtn" style="margin-left:4px;border:none;background:none;font-size:15px" onclick="window._o3dCloseDrawer()" title="收起面板">×</button>
          </div>
          <div class="o3d-drawer-body" id="o3d-drawer-body"></div>
        </div>
      </div>`;

    bindCanvasEvents(document.getElementById('o3d-canvas'));

    document.getElementById('o3d-search').oninput = e => { ST.searchQuery = e.target.value.trim(); };
    document.getElementById('o3d-sub-search').oninput = e => {
      ST.subPickerQuery = e.target.value.trim();
      renderSubPickerList();
    };
    document.addEventListener('click', () => {
      if (ST.subPickerOpen) {
        ST.subPickerOpen = false;
        const pop = document.getElementById('o3d-sub-pop');
        if (pop) pop.classList.remove('open');
      }
    });
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape' && ST.subPickerOpen) {
        ST.subPickerOpen = false;
        const pop = document.getElementById('o3d-sub-pop');
        if (pop) pop.classList.remove('open');
      }
    });
    document.querySelectorAll('#o3d-seg-layout button').forEach(b => {
      b.onclick = () => {
        ST.layout = b.dataset.lym;
        ST.physicsRunning = true;
        document.querySelectorAll('#o3d-seg-layout button').forEach(x => x.classList.toggle('on', x === b));
      };
    });
    document.querySelectorAll('.o3d-flt[data-ly]').forEach(ch => {
      ch.onclick = () => {
        const k = ch.dataset.ly;
        ST.layers[k] = !ST.layers[k];
        ch.classList.toggle('on', ST.layers[k]);
      };
    });

    document.getElementById('o3d-open-evolve').onclick = () => {
      if (ST.drawerOpen && ST.drawerTab === 'evolve') closeDrawer(); else openDrawer('evolve');
    };
    document.getElementById('o3d-open-prune').onclick = () => {
      if (ST.drawerOpen && ST.drawerTab === 'prune') closeDrawer(); else openDrawer('prune');
    };
    document.querySelectorAll('.o3d-dtab').forEach(t => {
      t.onclick = () => openDrawer(t.dataset.tab);
    });

    document.getElementById('o3d-btn-reset').onclick = () => {
      ST.rotX = 0.30; ST.rotY = -0.52; ST.targetPanX = 0; ST.targetPanY = 0; ST.targetZoom = 1.02;
    };
    document.getElementById('o3d-btn-rot').onclick = e => {
      ST.autoRotate = !ST.autoRotate; e.target.classList.toggle('on', ST.autoRotate);
    };
    document.getElementById('o3d-btn-phys').onclick = e => {
      ST.physicsRunning = !ST.physicsRunning; e.target.classList.toggle('on', ST.physicsRunning);
    };
    document.getElementById('o3d-btn-elbl').onclick = e => {
      ST.showEdgeLabels = !ST.showEdgeLabels; e.target.classList.toggle('on', ST.showEdgeLabels);
    };
    document.getElementById('o3d-btn-tuning').onclick = e => {
      ST.showPhysicsPop = !ST.showPhysicsPop;
      document.getElementById('o3d-pop').classList.toggle('open', ST.showPhysicsPop);
      e.target.classList.toggle('on', ST.showPhysicsPop);
    };
    document.getElementById('o3d-btn-unpin').onclick = () => { ST.nodes.forEach(n => n.pinned = false); };

    document.getElementById('o3d-sl-rep').oninput = e => { ST.repulsion = Number(e.target.value); };
    document.getElementById('o3d-sl-dist').oninput = e => { ST.linkDist = Number(e.target.value); };
    document.getElementById('o3d-sl-size').oninput = e => { ST.nodeScale = Number(e.target.value); };
    document.getElementById('o3d-chk-sup').onchange = e => { ST.includeSuperseded = e.target.checked; refreshGraph(false); };
    document.getElementById('o3d-chk-arc').onchange = e => { ST.includeArchived = e.target.checked; refreshGraph(false); };

    await refreshGraph(false);
    ST.rafId = requestAnimationFrame(renderFrame);
    ST.pollTimer = setInterval(pollRevision, 2500);
  };
})();
