/**
 * 3D Living Agent Office ("The Delegation" style) for Agent Workflow Monitor.
 * Pure procedural Three.js geometry (zero external 3D asset downloads) featuring:
 * - Detailed architectural studio (wood slat wall, sunlit windows, sprint whiteboard,
 *   live status wall TV, espresso bar with rising steam, plush lounge sofa, blinking
 *   server rack, bookshelves, multi-leaf potted plants, zoned rugs)
 * - Personalized workstations (oak desks, dual/ultrawide monitors with procedural
 *   CanvasTextures, desk mats, keyboards, mice, mugs, articulated lamps, drawing tablets,
 *   5-star ergonomic chairs)
 * - Lively autonomous agents (eye blinking, desk typing with rising spark motes,
 *   visiting espresso bar / whiteboard / server rack / lounge, social chatting when
 *   near peers, celebratory hops, orbit/zoom camera, raycast click-to-inspect).
 *
 * Milestone 3B GPU / draw-call / allocation / lifecycle architecture:
 * - InstancedMesh batching + shared/merged geometries (<100 total WebGL draw calls)
 * - Visibility, IntersectionObserver, ResizeObserver, zero-dimension auto-pause & dispose()
 * - Zero per-frame allocations & forced layout reads; 0.5px quantized bubble dirty-checking
 * - Shared monitor textures, memoized wall TV uploads, and soft idle FPS throttling
 */

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import {
  AGENT_RADIUS,
  DESK_SLOTS,
  STUDIO_POI_SPECS,
  StudioNavigator,
  isPointClear,
  resolveStaticCollisions,
} from "./office3d-nav.js";

const ROLE_VISUALS = {
  "product-manager": { color: 0x14b8a6, label: "Product Mgr", hat: "cap", desk: 0, style: "pm" },
  "software-architect": { color: 0x7c3aed, label: "Architect", hat: "glasses", desk: 1, style: "code" },
  orchestrator: { color: 0x2563eb, label: "Orchestrator", hat: "headset", desk: 2, style: "ops" },
  implementer: { color: 0x0ea5e9, label: "Implementer", hat: "cap", desk: 3, style: "code" },
  "technical-artist": { color: 0x10b981, label: "Tech Artist", hat: "beret", desk: 4, style: "art" },
  "character-artist": { color: 0xa855f7, label: "Char Artist", hat: "beret", desk: 5, style: "art" },
  designer: { color: 0xf59e0b, label: "Designer", hat: "beret", desk: 6, style: "art" },
  "art-reviewer": { color: 0xec4899, label: "Art Reviewer", hat: "glasses", desk: 7, style: "art" },
  "code-reviewer": { color: 0xef4444, label: "Code Reviewer", hat: "cap", desk: 8, style: "code" },
};

// Meaningful Studio Points of Interest (sourced from collision-verified office3d-nav.js)
const STUDIO_POIS = STUDIO_POI_SPECS.map((p) => ({
  pos: new THREE.Vector3(p.x, 0, p.z),
  faceYaw: p.faceYaw,
  action: p.action,
}));

const IDLE_FRAME_INTERVAL_MS = 1000 / 24; // Soft ~24 FPS when studio & camera are idle
const LAMP_COLOR_WORKING = 0xfffbeb;
const LAMP_COLOR_IDLE = 0xd4a34a;

// ---------- Geometry Merge & Instancing Helpers ----------

const _buildObj = new THREE.Object3D();
const _buildMat = new THREE.Matrix4();

function composeMat(px, py, pz, sx = 1, sy = 1, sz = 1, rx = 0, ry = 0, rz = 0, parentMat = null) {
  _buildObj.position.set(px, py, pz);
  _buildObj.rotation.set(rx, ry, rz);
  _buildObj.scale.set(sx, sy, sz);
  _buildObj.updateMatrix();
  if (parentMat) {
    _buildMat.multiplyMatrices(parentMat, _buildObj.matrix);
    return _buildMat;
  }
  return _buildObj.matrix;
}

function transformGeo(geo, px = 0, py = 0, pz = 0, sx = 1, sy = 1, sz = 1, rx = 0, ry = 0, rz = 0) {
  geo.applyMatrix4(composeMat(px, py, pz, sx, sy, sz, rx, ry, rz));
  return geo;
}

/**
 * Merge multiple compatible BufferGeometries (position, normal, optional uv) into one
 * BufferGeometry and dispose all temporary input geometries.
 */
function mergeGeometries(geos) {
  let totalVerts = 0;
  let totalIndices = 0;
  let hasUv = true;

  for (let i = 0; i < geos.length; i++) {
    const g = geos[i];
    const pos = g.attributes.position;
    totalVerts += pos.count;
    totalIndices += g.index ? g.index.count : pos.count;
    if (!g.attributes.uv) hasUv = false;
  }

  const positions = new Float32Array(totalVerts * 3);
  const normals = new Float32Array(totalVerts * 3);
  const uvs = hasUv ? new Float32Array(totalVerts * 2) : null;
  const indices = totalVerts > 65535 ? new Uint32Array(totalIndices) : new Uint16Array(totalIndices);

  let vertOffset = 0;
  let idxOffset = 0;

  for (let i = 0; i < geos.length; i++) {
    const g = geos[i];
    const pos = g.attributes.position;
    const norm = g.attributes.normal;
    const uv = g.attributes.uv;
    const count = pos.count;

    positions.set(pos.array, vertOffset * 3);
    if (norm) normals.set(norm.array, vertOffset * 3);
    if (hasUv && uv) uvs.set(uv.array, vertOffset * 2);

    if (g.index) {
      const idxArr = g.index.array;
      for (let k = 0; k < idxArr.length; k++) {
        indices[idxOffset++] = idxArr[k] + vertOffset;
      }
    } else {
      for (let k = 0; k < count; k++) {
        indices[idxOffset++] = vertOffset + k;
      }
    }

    vertOffset += count;
    g.dispose();
  }

  const merged = new THREE.BufferGeometry();
  merged.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  merged.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  if (hasUv) merged.setAttribute("uv", new THREE.BufferAttribute(uvs, 2));
  merged.setIndex(new THREE.BufferAttribute(indices, 1));
  merged.computeBoundingSphere();
  return merged;
}

class InstanceCollector {
  constructor(geometry, material, { castShadow = false, receiveShadow = false, colored = false, dynamic = false } = {}) {
    this.geometry = geometry;
    this.material = material;
    this.castShadow = castShadow;
    this.receiveShadow = receiveShadow;
    this.colored = colored;
    this.dynamic = dynamic;
    this.matrices = [];
    this.colors = colored ? [] : null;
  }

  add(matrix, colorHex = null) {
    this.matrices.push(matrix.clone());
    if (this.colored) this.colors.push(colorHex !== null ? colorHex : 0xffffff);
    return this.matrices.length - 1;
  }

  build(parent) {
    const count = this.matrices.length;
    if (!count) return null;
    const mesh = new THREE.InstancedMesh(this.geometry, this.material, count);
    mesh.castShadow = this.castShadow;
    mesh.receiveShadow = this.receiveShadow;
    mesh.frustumCulled = false;
    if (this.dynamic) mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    const tmpCol = this.colored ? new THREE.Color() : null;
    for (let i = 0; i < count; i++) {
      mesh.setMatrixAt(i, this.matrices[i]);
      if (this.colored) {
        tmpCol.setHex(this.colors[i]);
        mesh.setColorAt(i, tmpCol);
      }
    }
    mesh.instanceMatrix.needsUpdate = true;
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
    parent.add(mesh);
    return mesh;
  }
}

// ---------- Procedural Canvas Textures ----------

function createWoodPlankTexture() {
  const c = document.createElement("canvas");
  c.width = 256;
  c.height = 256;
  const ctx = c.getContext("2d");
  ctx.fillStyle = "#473528";
  ctx.fillRect(0, 0, 256, 256);
  const tones = ["#4a372a", "#543f30", "#423024", "#503c2d"];
  for (let i = 0; i < 8; i++) {
    ctx.fillStyle = tones[i % tones.length];
    ctx.fillRect(0, i * 32, 256, 31);
    ctx.fillStyle = "rgba(15, 10, 6, 0.3)";
    ctx.fillRect(0, i * 32 + 31, 256, 1);
    for (let g = 0; g < 6; g++) {
      ctx.fillStyle = "rgba(255, 224, 188, 0.07)";
      ctx.fillRect((i * 41 + g * 37) % 240, i * 32 + 4 + g * 4, 48, 2);
    }
  }
  const tex = new THREE.CanvasTexture(c);
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.RepeatWrapping;
  tex.repeat.set(3, 5);
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

function createWhiteboardTexture() {
  const c = document.createElement("canvas");
  c.width = 512;
  c.height = 256;
  const ctx = c.getContext("2d");

  ctx.fillStyle = "#111827";
  ctx.fillRect(0, 0, 512, 256);
  ctx.fillStyle = "#243047";
  for (let x = 20; x < 500; x += 24) {
    for (let y = 20; y < 240; y += 24) {
      ctx.fillRect(x, y, 2, 2);
    }
  }

  ctx.fillStyle = "#e2e8f0";
  ctx.font = "bold 18px ui-sans-serif, system-ui, sans-serif";
  ctx.fillText("SPRINT ARCHITECTURE & PIPELINE", 22, 34);
  ctx.fillStyle = "#38bdf8";
  ctx.fillRect(22, 42, 160, 3);

  const stickies = [
    { x: 24, y: 62, col: "#ca8a04", t: "SPEC" },
    { x: 96, y: 62, col: "#2563eb", t: "ARCH" },
    { x: 168, y: 62, col: "#059669", t: "IMPL" },
    { x: 24, y: 128, col: "#db2777", t: "ART" },
    { x: 96, y: 128, col: "#d97706", t: "GATES" },
    { x: 168, y: 128, col: "#7c3aed", t: "SHIP" },
  ];
  for (const s of stickies) {
    ctx.fillStyle = "rgba(0, 0, 0, 0.35)";
    ctx.fillRect(s.x + 3, s.y + 3, 56, 48);
    ctx.fillStyle = s.col;
    ctx.fillRect(s.x, s.y, 56, 48);
    ctx.fillStyle = "#f8fafc";
    ctx.font = "bold 11px ui-monospace, monospace";
    ctx.fillText(s.t, s.x + 8, s.y + 18);
    ctx.fillStyle = "rgba(248, 250, 252, 0.5)";
    ctx.fillRect(s.x + 8, s.y + 26, 38, 3);
    ctx.fillRect(s.x + 8, s.y + 34, 28, 3);
  }

  ctx.strokeStyle = "#38bdf8";
  ctx.lineWidth = 3;
  const boxes = [
    [274, 72, 68, 32, "#1e3a5f"],
    [388, 56, 86, 32, "#134e4a"],
    [388, 108, 86, 32, "#451a03"],
    [336, 174, 104, 34, "#3b0764"],
  ];
  ctx.beginPath();
  ctx.moveTo(342, 88);
  ctx.lineTo(388, 72);
  ctx.moveTo(342, 88);
  ctx.lineTo(388, 124);
  ctx.moveTo(430, 88);
  ctx.lineTo(395, 174);
  ctx.moveTo(430, 140);
  ctx.lineTo(395, 174);
  ctx.stroke();

  for (const [bx, by, bw, bh, fill] of boxes) {
    ctx.fillStyle = fill;
    ctx.fillRect(bx, by, bw, bh);
    ctx.strokeStyle = "#64748b";
    ctx.lineWidth = 2;
    ctx.strokeRect(bx, by, bw, bh);
  }

  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

function createMonitorTexture(mode, style, accentHex) {
  const c = document.createElement("canvas");
  c.width = 256;
  c.height = 144;
  const ctx = c.getContext("2d");
  const accent = `#${accentHex.toString(16).padStart(6, "0")}`;

  if (mode === "idle") {
    ctx.fillStyle = "#1e293b";
    ctx.fillRect(0, 0, 256, 144);
    ctx.fillStyle = "#334155";
    ctx.fillRect(12, 14, 72, 8);
    ctx.fillStyle = accent;
    ctx.globalAlpha = 0.55;
    ctx.fillRect(12, 32, 42, 6);
    ctx.globalAlpha = 1;
    ctx.fillStyle = "#273549";
    ctx.fillRect(12, 48, 232, 82);
  } else if (mode === "working") {
    ctx.fillStyle = "#0b1324";
    ctx.fillRect(0, 0, 256, 144);
    ctx.fillStyle = "#172540";
    ctx.fillRect(0, 0, 256, 18);
    ctx.fillStyle = "#22d3ee";
    ctx.fillRect(8, 6, 6, 6);
    ctx.fillStyle = "#38bdf8";
    ctx.fillRect(20, 6, 48, 5);

    if (style === "art") {
      ctx.fillStyle = "#1e293b";
      ctx.fillRect(10, 26, 44, 108);
      const swatches = ["#f59e0b", "#ec4899", "#10b981", "#a855f7", "#38bdf8"];
      swatches.forEach((s, i) => {
        ctx.fillStyle = s;
        ctx.fillRect(16, 34 + i * 18, 32, 12);
      });
      ctx.fillStyle = "#0f172a";
      ctx.fillRect(62, 26, 184, 108);
      ctx.fillStyle = accent;
      ctx.beginPath();
      ctx.arc(154, 80, 34, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#fde68a";
      ctx.beginPath();
      ctx.arc(176, 66, 16, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.fillStyle = "#111c33";
      ctx.fillRect(0, 18, 46, 126);
      const colors = ["#38bdf8", "#34d399", "#f472b6", "#facc15", "#a78bfa", "#cbd5e1"];
      for (let row = 0; row < 10; row++) {
        const y = 26 + row * 11;
        const indent = (row % 3) * 14;
        ctx.fillStyle = colors[row % colors.length];
        ctx.fillRect(56 + indent, y, 36 + ((row * 29) % 70), 5);
        ctx.fillStyle = "#475569";
        ctx.fillRect(102 + indent + ((row * 17) % 50), y, 32 + ((row * 13) % 45), 5);
      }
    }
  } else if (mode === "done") {
    ctx.fillStyle = "#062b22";
    ctx.fillRect(0, 0, 256, 144);
    ctx.strokeStyle = "#34d399";
    ctx.lineWidth = 8;
    ctx.beginPath();
    ctx.arc(128, 72, 34, 0, Math.PI * 2);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(112, 72);
    ctx.lineTo(124, 84);
    ctx.lineTo(146, 60);
    ctx.stroke();
  } else if (mode === "failed") {
    ctx.fillStyle = "#330b14";
    ctx.fillRect(0, 0, 256, 144);
    ctx.fillStyle = "#fb7185";
    ctx.fillRect(16, 22, 224, 14);
    ctx.fillStyle = "#fda4af";
    for (let i = 0; i < 4; i++) {
      ctx.fillRect(16, 48 + i * 18, 120 + (i % 2) * 70, 8);
    }
  }

  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  return tex;
}

function createWallTvCanvas() {
  const canvas = document.createElement("canvas");
  canvas.width = 512;
  canvas.height = 256;
  const ctx = canvas.getContext("2d");
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;

  let lastDrawKey = "";

  const draw = (title, ver, workingCount, doneCount, totalCount) => {
    const safeTitle = (title || "AGENT STUDIO").slice(0, 26);
    const safeVer = ver || "READY";
    const total = totalCount || 0;
    const statusLabel = workingCount > 0 ? "LIVE" : "STANDBY";
    const key = `${safeTitle}|${safeVer}|${workingCount}|${doneCount}|${total}|${statusLabel}`;
    if (key === lastDrawKey) return false;
    lastDrawKey = key;

    ctx.fillStyle = "#0b1220";
    ctx.fillRect(0, 0, 512, 256);

    ctx.fillStyle = "#111c33";
    ctx.fillRect(0, 0, 512, 52);
    ctx.fillStyle = "#22d3ee";
    ctx.beginPath();
    ctx.arc(28, 26, 7, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = "#f8fafc";
    ctx.font = "bold 22px ui-sans-serif, system-ui, sans-serif";
    ctx.fillText(safeTitle, 46, 33);
    ctx.fillStyle = "#38bdf8";
    ctx.font = "bold 18px ui-monospace, monospace";
    ctx.fillText(safeVer, 386, 32);

    const tiles = [
      { label: "ACTIVE AGENTS", val: String(workingCount), col: "#22d3ee" },
      { label: "COMPLETED", val: `${doneCount}/${total}`, col: "#34d399" },
      { label: "STUDIO STATUS", val: statusLabel, col: workingCount > 0 ? "#38bdf8" : "#94a3b8" },
    ];
    for (let i = 0; i < tiles.length; i++) {
      const m = tiles[i];
      const x = 22 + i * 160;
      ctx.fillStyle = "#15213a";
      ctx.fillRect(x, 72, 148, 86);
      ctx.fillStyle = "#94a3b8";
      ctx.font = "bold 12px ui-sans-serif, system-ui, sans-serif";
      ctx.fillText(m.label, x + 14, 96);
      ctx.fillStyle = m.col;
      ctx.font = "bold 30px ui-monospace, monospace";
      ctx.fillText(m.val, x + 14, 138);
    }

    const pct = total > 0 ? Math.min(1, doneCount / total) : 0;
    ctx.fillStyle = "#1e293b";
    ctx.fillRect(22, 184, 468, 22);
    ctx.fillStyle = "#10b981";
    ctx.fillRect(22, 184, Math.max(8, Math.round(468 * pct)), 22);
    ctx.fillStyle = "#cbd5e1";
    ctx.font = "bold 13px ui-monospace, monospace";
    ctx.fillText(`PIPELINE PROGRESS: ${Math.round(pct * 100)}%`, 22, 232);

    tex.needsUpdate = true;
    return true;
  };

  draw("AGENT STUDIO", "LIVE", 0, 0, 9);
  return { tex, draw };
}

// ---------- Instanced Character Rig (All 9 Agents in ~14 Draw Calls) ----------

function createInstancedCharacterRig(scene, roleEntries) {
  const count = roleEntries.length;
  const rigGroup = new THREE.Group();

  // Shared character materials (white base where setColorAt tints per agent)
  const bodyMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.35, metalness: 0.05 });
  const accentMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.4 });
  const whiteMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.25 });
  const darkMat = new THREE.MeshStandardMaterial({ color: 0x1e293b, roughness: 0.3 });
  const blushMat = new THREE.MeshStandardMaterial({ color: 0xfda4af, roughness: 0.6, transparent: true, opacity: 0.65 });

  // Shared geometries with local offsets pre-baked so parent bones drive instances directly
  const torsoGeo = transformGeo(new THREE.CapsuleGeometry(0.28, 0.32, 8, 16), 0, 0.62, 0);
  const badgeGeo = transformGeo(new THREE.BoxGeometry(0.11, 0.14, 0.03), 0.1, 0.68, 0.27);
  const headGeo = transformGeo(new THREE.SphereGeometry(0.36, 20, 16), 0, 0, 0, 1.06, 0.96, 1.0);
  const armGeo = new THREE.CapsuleGeometry(0.085, 0.24, 6, 10);
  const legLimbGeo = transformGeo(new THREE.CapsuleGeometry(0.085, 0.18, 6, 10), 0, -0.1, 0);
  const shoeGeo = transformGeo(new THREE.BoxGeometry(0.14, 0.09, 0.22), 0, -0.26, 0.04);
  const smileGeo = transformGeo(new THREE.TorusGeometry(0.072, 0.015, 8, 16, Math.PI), 0, -0.075, 0.34, 1, 1, 1, 0, 0, Math.PI);

  const eyeWhiteGeo = mergeGeometries([
    transformGeo(new THREE.SphereGeometry(0.072, 12, 10), -0.13, 0.02, 0.32),
    transformGeo(new THREE.SphereGeometry(0.072, 12, 10), 0.13, 0.02, 0.32),
    transformGeo(new THREE.SphereGeometry(0.014, 6, 6), -0.13 + 0.018, 0.04, 0.402),
    transformGeo(new THREE.SphereGeometry(0.014, 6, 6), 0.13 + 0.018, 0.04, 0.402),
  ]);
  const eyePupilGeo = mergeGeometries([
    transformGeo(new THREE.SphereGeometry(0.038, 10, 8), -0.13, 0.02, 0.375),
    transformGeo(new THREE.SphereGeometry(0.038, 10, 8), 0.13, 0.02, 0.375),
  ]);
  const cheeksGeo = mergeGeometries([
    transformGeo(new THREE.SphereGeometry(0.045, 8, 8), -0.21, -0.055, 0.31, 1.2, 0.65, 0.4),
    transformGeo(new THREE.SphereGeometry(0.045, 8, 8), 0.21, -0.055, 0.31, 1.2, 0.65, 0.4),
  ]);

  const capGeo = mergeGeometries([
    transformGeo(new THREE.SphereGeometry(0.375, 18, 12, 0, Math.PI * 2, 0, Math.PI * 0.5), 0, 0.06, 0),
    transformGeo(new THREE.CylinderGeometry(0.22, 0.24, 0.04, 16), 0, 0.12, 0.28, 1.0, 1.0, 1.35, 0.12, 0, 0),
  ]);
  const beretGeo = mergeGeometries([
    transformGeo(new THREE.SphereGeometry(0.34, 16, 12), 0.06, 0.32, -0.02, 1.25, 0.38, 1.18, 0, 0, -0.22),
    transformGeo(new THREE.CylinderGeometry(0.018, 0.018, 0.08, 6), 0.08, 0.45, -0.02),
  ]);
  const glassesGeo = mergeGeometries([
    transformGeo(new THREE.TorusGeometry(0.095, 0.014, 8, 18), -0.13, 0.02, 0.355),
    transformGeo(new THREE.TorusGeometry(0.095, 0.014, 8, 18), 0.13, 0.02, 0.355),
    transformGeo(new THREE.BoxGeometry(0.08, 0.018, 0.018), 0, 0.02, 0.355),
  ]);
  const headsetGeo = mergeGeometries([
    transformGeo(new THREE.TorusGeometry(0.39, 0.024, 8, 20, Math.PI), 0, 0.04, 0),
    transformGeo(new THREE.CylinderGeometry(0.09, 0.09, 0.06, 12), -0.38, 0.02, 0, 1, 1, 1, 0, 0, Math.PI / 2),
    transformGeo(new THREE.CylinderGeometry(0.09, 0.09, 0.06, 12), 0.38, 0.02, 0, 1, 1, 1, 0, 0, Math.PI / 2),
    transformGeo(new THREE.BoxGeometry(0.02, 0.02, 0.28), 0.28, -0.08, 0.18, 1, 1, 1, 0, -0.55, 0),
  ]);

  const makeDynInst = (geo, mat, instCount, castShadow, receiveShadow = false) => {
    if (!instCount) return null;
    const mesh = new THREE.InstancedMesh(geo, mat, instCount);
    mesh.castShadow = castShadow;
    mesh.receiveShadow = receiveShadow;
    mesh.frustumCulled = false;
    mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    rigGroup.add(mesh);
    return mesh;
  };

  const torsoInst = makeDynInst(torsoGeo, bodyMat, count, true, true);
  const badgeInst = makeDynInst(badgeGeo, whiteMat, count, false);
  const headInst = makeDynInst(headGeo, bodyMat, count, true, true);
  const eyeWhiteInst = makeDynInst(eyeWhiteGeo, whiteMat, count, false);
  const eyePupilInst = makeDynInst(eyePupilGeo, darkMat, count, false);
  const cheeksInst = makeDynInst(cheeksGeo, blushMat, count, false);
  const smilesInst = makeDynInst(smileGeo, darkMat, count, false);
  const armsInst = makeDynInst(armGeo, bodyMat, count * 2, true);
  const legLimbsInst = makeDynInst(legLimbGeo, bodyMat, count * 2, true);
  const shoesInst = makeDynInst(shoeGeo, whiteMat, count * 2, true);

  torsoInst.userData.pickStride = 1;
  headInst.userData.pickStride = 1;
  armsInst.userData.pickStride = 2;
  legLimbsInst.userData.pickStride = 2;

  // Count hats per type
  let capCount = 0;
  let beretCount = 0;
  let glassesCount = 0;
  let headsetCount = 0;
  for (let i = 0; i < count; i++) {
    const hat = roleEntries[i][1].hat;
    if (hat === "cap") capCount++;
    else if (hat === "beret") beretCount++;
    else if (hat === "glasses") glassesCount++;
    else if (hat === "headset") headsetCount++;
  }

  const capsInst = makeDynInst(capGeo, accentMat, capCount, true);
  const beretsInst = makeDynInst(beretGeo, accentMat, beretCount, true);
  const glassesInst = makeDynInst(glassesGeo, darkMat, glassesCount, false);
  const headsetsInst = makeDynInst(headsetGeo, darkMat, headsetCount, false);

  // Dispose unused hat geometries if any hat type had 0 count
  if (!capsInst) capGeo.dispose();
  if (!beretsInst) beretGeo.dispose();
  if (!glassesInst) glassesGeo.dispose();
  if (!headsetsInst) headsetGeo.dispose();

  // Assign per-instance role colors & hat slots
  const tmpColor = new THREE.Color();
  const accentColor = new THREE.Color();
  let capIdx = 0;
  let beretIdx = 0;
  let glassesIdx = 0;
  let headsetIdx = 0;
  const hatAssignments = [];

  for (let i = 0; i < count; i++) {
    const cfg = roleEntries[i][1];
    tmpColor.setHex(cfg.color);
    accentColor.copy(tmpColor).multiplyScalar(0.72);

    torsoInst.setColorAt(i, tmpColor);
    headInst.setColorAt(i, tmpColor);
    armsInst.setColorAt(i * 2, tmpColor);
    armsInst.setColorAt(i * 2 + 1, tmpColor);
    legLimbsInst.setColorAt(i * 2, tmpColor);
    legLimbsInst.setColorAt(i * 2 + 1, tmpColor);

    if (cfg.hat === "cap" && capsInst) {
      capsInst.setColorAt(capIdx, accentColor);
      hatAssignments.push({ inst: capsInst, slot: capIdx++ });
    } else if (cfg.hat === "beret" && beretsInst) {
      beretsInst.setColorAt(beretIdx, accentColor);
      hatAssignments.push({ inst: beretsInst, slot: beretIdx++ });
    } else if (cfg.hat === "glasses" && glassesInst) {
      hatAssignments.push({ inst: glassesInst, slot: glassesIdx++ });
    } else if (cfg.hat === "headset" && headsetsInst) {
      hatAssignments.push({ inst: headsetsInst, slot: headsetIdx++ });
    } else {
      hatAssignments.push({ inst: null, slot: -1 });
    }
  }

  for (const inst of [torsoInst, headInst, armsInst, legLimbsInst, capsInst, beretsInst]) {
    if (inst && inst.instanceColor) inst.instanceColor.needsUpdate = true;
  }

  // Single shared selection halo ring on the floor (hidden unless an agent is selected)
  const ringMat = new THREE.MeshBasicMaterial({
    color: 0xffffff,
    transparent: true,
    opacity: 0.0,
    side: THREE.DoubleSide,
  });
  const selectRing = new THREE.Mesh(new THREE.RingGeometry(0.42, 0.56, 28), ringMat);
  selectRing.rotation.x = -Math.PI / 2;
  selectRing.position.y = 0.025;
  selectRing.visible = false;
  rigGroup.add(selectRing);

  scene.add(rigGroup);

  const allDynamicInsts = [
    torsoInst,
    badgeInst,
    headInst,
    eyeWhiteInst,
    eyePupilInst,
    cheeksInst,
    smilesInst,
    armsInst,
    legLimbsInst,
    shoesInst,
    capsInst,
    beretsInst,
    glassesInst,
    headsetsInst,
  ].filter(Boolean);

  return {
    rigGroup,
    torsoInst,
    badgeInst,
    headInst,
    eyeWhiteInst,
    eyePupilInst,
    cheeksInst,
    smilesInst,
    armsInst,
    legLimbsInst,
    shoesInst,
    capsInst,
    beretsInst,
    glassesInst,
    headsetsInst,
    hatAssignments,
    selectRing,
    ringMat,
    pickMeshes: [torsoInst, headInst, armsInst, legLimbsInst],
    allDynamicInsts,
  };
}

function createCharacterBones() {
  const root = new THREE.Object3D();
  const headGroup = new THREE.Object3D();
  headGroup.position.y = 1.24;
  const eyeGroup = new THREE.Object3D();
  headGroup.add(eyeGroup);
  root.add(headGroup);

  const leftArm = new THREE.Object3D();
  leftArm.position.set(-0.34, 0.68, 0);
  root.add(leftArm);

  const rightArm = new THREE.Object3D();
  rightArm.position.set(0.34, 0.68, 0);
  root.add(rightArm);

  const leftLeg = new THREE.Object3D();
  leftLeg.position.set(-0.13, 0.32, 0);
  root.add(leftLeg);

  const rightLeg = new THREE.Object3D();
  rightLeg.position.set(0.13, 0.32, 0);
  root.add(rightLeg);

  return { root, headGroup, eyeGroup, leftArm, rightArm, leftLeg, rightLeg };
}

// ---------- Batched Procedural Studio Environment ----------

function buildOfficeEnvironment(scene) {
  const officeGroup = new THREE.Group();
  const animRefs = {
    serverLeds: [],
    serverLedsInst: null,
    steamPuffs: [],
    plantTrunksInst: null,
    plantLeavesInst: null,
    plantSwayList: [],
    wallTv: null,
  };

  // Shared materials
  const floorMat = new THREE.MeshStandardMaterial({ color: 0x1e293b, roughness: 0.72, metalness: 0.08 });
  const wallMat = new THREE.MeshStandardMaterial({ color: 0x243248, roughness: 0.8 });
  const oakMat = new THREE.MeshStandardMaterial({ color: 0xa47549, roughness: 0.56, metalness: 0.05 });
  const darkWoodMat = new THREE.MeshStandardMaterial({ color: 0x805836, roughness: 0.62 });
  const whiteMat = new THREE.MeshStandardMaterial({ color: 0x3b4c66, roughness: 0.5, metalness: 0.12 });
  const metalMat = new THREE.MeshStandardMaterial({ color: 0x64748b, roughness: 0.35, metalness: 0.45 });
  const darkMetalMat = new THREE.MeshStandardMaterial({ color: 0x162033, roughness: 0.35, metalness: 0.4 });
  const trimBlueMat = new THREE.MeshStandardMaterial({
    color: 0x38bdf8,
    emissive: 0x2563eb,
    emissiveIntensity: 0.55,
    roughness: 0.35,
  });
  const glassMat = new THREE.MeshStandardMaterial({
    color: 0x1e3a5f,
    emissive: 0x2563eb,
    emissiveIntensity: 0.62,
    roughness: 0.15,
    metalness: 0.15,
    transparent: true,
    opacity: 0.78,
  });
  const bookMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.65 });
  const mugMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.38 });
  const deskMatMaterial = new THREE.MeshStandardMaterial({
    color: 0xffffff,
    roughness: 0.85,
    transparent: true,
    opacity: 0.35,
  });
  const chairStripeMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.45 });
  const stickyMat = new THREE.MeshStandardMaterial({ color: 0xfef08a, roughness: 0.8 });
  const miniSuccMat = new THREE.MeshStandardMaterial({ color: 0x34d399, roughness: 0.6 });
  const sofaMat = new THREE.MeshStandardMaterial({ color: 0x3b82f6, roughness: 0.85 });
  const cushionMat = new THREE.MeshStandardMaterial({ color: 0xfbbf24, roughness: 0.85 });
  const lampBulbMat = new THREE.MeshBasicMaterial({ color: 0xffffff });
  const ledMat = new THREE.MeshBasicMaterial({ color: 0xffffff });

  // Shared primitive geometries
  const unitBoxGeo = new THREE.BoxGeometry(1, 1, 1);
  const mugGeo = new THREE.CylinderGeometry(0.055, 0.05, 0.11, 10);
  const stoolSeatGeo = new THREE.CylinderGeometry(0.22, 0.22, 0.06, 16);
  const stoolPostGeo = new THREE.CylinderGeometry(0.035, 0.12, 0.45, 10);
  const lampBaseGeo = new THREE.CylinderGeometry(0.09, 0.1, 0.03, 12);
  const lampArmGeo = new THREE.CylinderGeometry(0.015, 0.015, 0.42, 8);
  const lampHeadGeo = new THREE.ConeGeometry(0.11, 0.14, 12);
  const lampBulbGeo = new THREE.SphereGeometry(0.045, 8, 8);
  const miniPotGeo = new THREE.CylinderGeometry(0.055, 0.045, 0.08, 8);
  const miniSuccGeo = new THREE.DodecahedronGeometry(0.06, 0);
  const chairPostGeo = new THREE.CylinderGeometry(0.04, 0.04, 0.36, 10);
  const moteGeo = new THREE.OctahedronGeometry(0.055, 0);

  // Shared dual-monitor screen geometry across all 9 desks (cuts 18 screen meshes -> 9)
  const dualScreenGeo = mergeGeometries([
    transformGeo(new THREE.PlaneGeometry(0.76, 0.39), -0.14, 1.07, -0.214),
    transformGeo(new THREE.PlaneGeometry(0.4, 0.32), 0.49, 1.03, -0.158, 1, 1, 1, 0, -0.34, 0),
  ]);

  // Instanced static collectors (groups identical materials + shadow settings)
  const wallBoxes = new InstanceCollector(unitBoxGeo, wallMat, { receiveShadow: true });
  const borderBars = new InstanceCollector(unitBoxGeo, trimBlueMat);
  const woodSlats = new InstanceCollector(unitBoxGeo, darkWoodMat); // castShadow: false
  const darkMetalShadowBoxes = new InstanceCollector(unitBoxGeo, darkMetalMat, { castShadow: true, receiveShadow: true });
  const darkMetalNoShadowBoxes = new InstanceCollector(unitBoxGeo, darkMetalMat);
  const oakShadowBoxes = new InstanceCollector(unitBoxGeo, oakMat, { castShadow: true, receiveShadow: true });
  const whiteShadowBoxes = new InstanceCollector(unitBoxGeo, whiteMat, { castShadow: true, receiveShadow: true });
  const whiteNoShadowBoxes = new InstanceCollector(unitBoxGeo, whiteMat);
  const metalNoShadowBoxes = new InstanceCollector(unitBoxGeo, metalMat);
  const sofaShadowBoxes = new InstanceCollector(unitBoxGeo, sofaMat, { castShadow: true, receiveShadow: true });
  const booksBatch = new InstanceCollector(unitBoxGeo, bookMat, { colored: true }); // castShadow: false
  const ledsBatch = new InstanceCollector(unitBoxGeo, ledMat, { colored: true });
  const mugsBatch = new InstanceCollector(mugGeo, mugMat, { colored: true }); // castShadow: false
  const stoolSeatsBatch = new InstanceCollector(stoolSeatGeo, whiteMat, { castShadow: true });
  const stoolPostsBatch = new InstanceCollector(stoolPostGeo, metalMat);
  const deskMatsBatch = new InstanceCollector(unitBoxGeo, deskMatMaterial, { colored: true });
  const chairStripesBatch = new InstanceCollector(unitBoxGeo, chairStripeMat, { colored: true });
  const stickyNotesBatch = new InstanceCollector(unitBoxGeo, stickyMat);
  const lampBasesBatch = new InstanceCollector(lampBaseGeo, darkMetalMat);
  const lampArmsBatch = new InstanceCollector(lampArmGeo, darkMetalMat);
  const lampHeadsBatch = new InstanceCollector(lampHeadGeo, darkMetalMat);
  const lampBulbsBatch = new InstanceCollector(lampBulbGeo, lampBulbMat, { colored: true });
  const miniPotsBatch = new InstanceCollector(miniPotGeo, whiteMat);
  const miniSuccsBatch = new InstanceCollector(miniSuccGeo, miniSuccMat);
  const chairPostsBatch = new InstanceCollector(chairPostGeo, darkMetalMat);

  // Main studio floor
  const floor = new THREE.Mesh(new THREE.PlaneGeometry(26, 18), floorMat);
  floor.rotation.x = -Math.PI / 2;
  floor.receiveShadow = true;
  officeGroup.add(floor);

  // Subtle architectural tile grid
  const grid = new THREE.GridHelper(22, 22, 0x334155, 0x263449);
  grid.position.y = 0.004;
  officeGroup.add(grid);

  // Warm walnut plank zone on the right (Coffee & Collab Lounge)
  const woodZone = new THREE.Mesh(
    new THREE.PlaneGeometry(3.8, 9.6),
    new THREE.MeshStandardMaterial({ map: createWoodPlankTexture(), roughness: 0.68 })
  );
  woodZone.rotation.x = -Math.PI / 2;
  woodZone.position.set(6.45, 0.009, 0.0);
  woodZone.receiveShadow = true;
  officeGroup.add(woodZone);

  // Soft woven rugs for visual warmth & zoning
  const centerRug = new THREE.Mesh(
    new THREE.BoxGeometry(5.6, 0.018, 2.2),
    new THREE.MeshStandardMaterial({ color: 0x283854, roughness: 0.92 })
  );
  centerRug.position.set(-0.6, 0.01, -0.55);
  centerRug.receiveShadow = true;
  officeGroup.add(centerRug);

  const loungeRug = new THREE.Mesh(
    new THREE.CylinderGeometry(1.65, 1.65, 0.018, 28),
    new THREE.MeshStandardMaterial({ color: 0x4a3728, roughness: 0.92 })
  );
  loungeRug.position.set(6.55, 0.015, 2.1);
  loungeRug.receiveShadow = true;
  officeGroup.add(loungeRug);

  // Crisp cobalt-blue studio floor boundary (4 instanced bars)
  const borderPts = [
    [-8.5, -5.05],
    [8.5, -5.05],
    [8.5, 5.05],
    [-8.5, 5.05],
  ];
  for (let i = 0; i < 4; i++) {
    const a = borderPts[i];
    const b = borderPts[(i + 1) % 4];
    const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
    const rotY = Math.abs(a[1] - b[1]) > 0.1 ? Math.PI / 2 : 0;
    borderBars.add(composeMat((a[0] + b[0]) * 0.5, 0.018, (a[1] + b[1]) * 0.5, len, 0.02, 0.08, 0, rotY, 0));
  }

  // ---------- Architectural Back Wall & Sunlit Left Window Wall ----------
  wallBoxes.add(composeMat(0, 1.575, -5.12, 17.1, 3.15, 0.18));
  wallBoxes.add(composeMat(-8.55, 0.425, 0, 0.18, 0.85, 10.2));

  // Decorative warm oak acoustic wall slats (~43 slats in 1 InstancedMesh, no shadow)
  for (let sx = -7.8; sx <= 7.8; sx += 0.24) {
    if ((sx > -5.5 && sx < -1.7) || (sx > -1.2 && sx < 1.3)) continue;
    woodSlats.add(composeMat(sx, 1.52, -5.01, 0.08, 2.75, 0.05));
  }

  // Large Sprint Whiteboard on Back-Left Wall
  const wbFrame = new THREE.Mesh(new THREE.BoxGeometry(3.5, 1.65, 0.08), metalMat);
  wbFrame.position.set(-3.6, 1.72, -4.99);
  wbFrame.castShadow = true;
  officeGroup.add(wbFrame);

  const wbTex = createWhiteboardTexture();
  const wbFace = new THREE.Mesh(
    new THREE.PlaneGeometry(3.34, 1.5),
    new THREE.MeshStandardMaterial({
      map: wbTex,
      emissiveMap: wbTex,
      emissive: 0xffffff,
      emissiveIntensity: 0.28,
      roughness: 0.3,
    })
  );
  wbFace.position.set(-3.6, 1.72, -4.945);
  officeGroup.add(wbFace);

  metalNoShadowBoxes.add(composeMat(-3.6, 0.88, -4.92, 1.1, 0.04, 0.1));

  // Live Wall Status TV / Dashboard Display (Center Back Wall)
  darkMetalShadowBoxes.add(composeMat(0.05, 1.82, -4.98, 2.35, 1.28, 0.09));

  const wallTv = createWallTvCanvas();
  animRefs.wallTv = wallTv;
  const tvScreen = new THREE.Mesh(
    new THREE.PlaneGeometry(2.2, 1.14),
    new THREE.MeshStandardMaterial({
      map: wallTv.tex,
      emissiveMap: wallTv.tex,
      emissive: 0xffffff,
      emissiveIntensity: 0.72,
      roughness: 0.2,
    })
  );
  tvScreen.position.set(0.05, 1.82, -4.93);
  officeGroup.add(tvScreen);

  // Left Architectural Sunlit Window Wall (top rail, mullions, glass)
  darkMetalNoShadowBoxes.add(composeMat(-8.55, 3.05, 0, 0.2, 0.16, 10.2));
  for (let wz = -4.8; wz <= 4.8; wz += 2.4) {
    darkMetalShadowBoxes.add(composeMat(-8.55, 1.95, wz, 0.14, 2.25, 0.1));
  }
  const windowGlass = new THREE.Mesh(new THREE.PlaneGeometry(9.8, 2.15), glassMat);
  windowGlass.rotation.y = Math.PI / 2;
  windowGlass.position.set(-8.5, 1.92, 0);
  officeGroup.add(windowGlass);

  // ---------- Back Credenzas, Books, Server Rack & Espresso Bar ----------
  whiteShadowBoxes.add(composeMat(-3.6, 0.38, -4.65, 3.2, 0.76, 0.56));

  const bookColors = [0x3b82f6, 0xef4444, 0xf59e0b, 0x10b981, 0x8b5cf6, 0xec4899, 0x06b6d4];
  for (let i = 0; i < 11; i++) {
    const bh = 0.22 + (i % 3) * 0.05;
    booksBatch.add(composeMat(-4.85 + i * 0.075, 0.76 + bh / 2, -4.65, 0.06, bh, 0.22), bookColors[i % bookColors.length]);
  }

  // Miniature Glowing Server / Build Rack
  darkMetalShadowBoxes.add(composeMat(3.45, 0.76, -4.62, 0.72, 1.52, 0.62));
  const ledColors = [0x22d3ee, 0x34d399, 0x34d399, 0xf59e0b, 0x38bdf8, 0x34d399];
  for (let r = 0; r < 6; r++) {
    metalNoShadowBoxes.add(composeMat(3.45, 0.32 + r * 0.2, -4.3, 0.62, 0.14, 0.04));
    const idx = ledsBatch.add(composeMat(3.66, 0.32 + r * 0.2, -4.275, 0.07, 0.04, 0.02), ledColors[r]);
    animRefs.serverLeds.push({ idx, phase: r * 1.3, baseColor: ledColors[r], wasLit: true });
  }

  // Espresso Bar / Coffee Counter
  oakShadowBoxes.add(composeMat(6.55, 0.43, -4.55, 2.3, 0.86, 0.68));
  whiteShadowBoxes.add(composeMat(6.55, 0.88, -4.55, 2.38, 0.06, 0.74));
  darkMetalShadowBoxes.add(composeMat(6.75, 1.14, -4.58, 0.56, 0.46, 0.4));

  const espressoAccent = new THREE.Mesh(
    new THREE.BoxGeometry(0.58, 0.08, 0.42),
    new THREE.MeshStandardMaterial({ color: 0xef4444, roughness: 0.3 })
  );
  espressoAccent.position.set(6.75, 1.36, -4.58);
  officeGroup.add(espressoAccent);

  for (const [mx, mz, col] of [
    [6.0, -4.45, 0xffffff],
    [6.18, -4.52, 0xfef08a],
    [6.34, -4.44, 0xbae6fd],
  ]) {
    mugsBatch.add(composeMat(mx, 0.96, mz, 1, 1, 1), col);
  }

  // Rising animated coffee steam puffs (shared sphere geometry)
  const steamGeo = new THREE.SphereGeometry(0.055, 8, 8);
  for (let i = 0; i < 4; i++) {
    const sMat = new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.45 });
    const puff = new THREE.Mesh(steamGeo, sMat);
    puff.position.set(6.75, 1.45 + i * 0.15, -4.45);
    officeGroup.add(puff);
    animRefs.steamPuffs.push({ mesh: puff, mat: sMat, basePos: new THREE.Vector3(6.75, 1.42, -4.42), phase: i * 1.55 });
  }

  // Office Water Cooler
  whiteShadowBoxes.add(composeMat(8.05, 0.44, -2.5, 0.46, 0.88, 0.46));
  const coolerJug = new THREE.Mesh(
    new THREE.CylinderGeometry(0.17, 0.17, 0.44, 14),
    new THREE.MeshStandardMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.65, roughness: 0.15 })
  );
  coolerJug.position.set(8.05, 1.1, -2.5);
  officeGroup.add(coolerJug);

  // ---------- Collaboration Table & Cozy Lounge Sofa ----------
  const tableTop = new THREE.Mesh(new THREE.CylinderGeometry(0.95, 0.95, 0.07, 28), oakMat);
  tableTop.position.set(6.55, 0.72, 1.85);
  tableTop.castShadow = true;
  tableTop.receiveShadow = true;
  officeGroup.add(tableTop);

  const tableLeg = new THREE.Mesh(new THREE.CylinderGeometry(0.08, 0.26, 0.7, 16), darkMetalMat);
  tableLeg.position.set(6.55, 0.35, 1.85);
  officeGroup.add(tableLeg);

  metalNoShadowBoxes.add(composeMat(6.3, 0.77, 1.72, 0.36, 0.025, 0.25, 0, 0.4, 0));
  metalNoShadowBoxes.add(composeMat(6.23, 0.87, 1.62, 0.36, 0.22, 0.02, -0.25, 0.4, 0));

  for (const [sx, sz] of [
    [5.55, 1.5],
    [7.55, 1.5],
    [6.55, 0.75],
  ]) {
    stoolSeatsBatch.add(composeMat(sx, 0.46, sz));
    stoolPostsBatch.add(composeMat(sx, 0.225, sz));
  }

  // Cozy Lounge Sofa
  sofaShadowBoxes.add(composeMat(6.55, 0.24, 4.18, 2.15, 0.36, 0.82));
  sofaShadowBoxes.add(composeMat(6.55, 0.54, 4.48, 2.15, 0.56, 0.22));
  sofaShadowBoxes.add(composeMat(5.52, 0.38, 4.18, 0.18, 0.46, 0.82));
  sofaShadowBoxes.add(composeMat(7.58, 0.38, 4.18, 0.18, 0.46, 0.82));

  const pillow = new THREE.Mesh(new THREE.BoxGeometry(0.32, 0.28, 0.14), cushionMat);
  pillow.position.set(5.86, 0.54, 4.26);
  pillow.rotation.z = 0.18;
  officeGroup.add(pillow);

  // ---------- Lush Potted Studio Plants (5 Plants -> 5 InstancedMeshes Total) ----------
  const plantSpots = [
    [-7.85, -4.35, 1.15, 0x9a4c32],
    [4.65, -4.45, 0.85, 0x334155],
    [-7.85, 4.25, 1.1, 0x9a4c32],
    [8.0, 4.25, 1.05, 0x334155],
    [-7.85, 0.0, 0.78, 0x334155],
  ];

  const plantPotMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.72 });
  const plantSoilMat = new THREE.MeshStandardMaterial({ color: 0x3b2f2f, roughness: 0.95 });
  const plantStemMat = new THREE.MeshStandardMaterial({ color: 0x15803d, roughness: 0.7 });
  const plantLeafMat = new THREE.MeshStandardMaterial({ color: 0xffffff, roughness: 0.52 });

  const plantPotGeo = new THREE.CylinderGeometry(0.26, 0.19, 0.4, 14);
  const plantRimGeo = new THREE.TorusGeometry(0.255, 0.028, 8, 18);
  const plantSoilGeo = new THREE.CircleGeometry(0.23, 12);
  const plantTrunkGeo = new THREE.CylinderGeometry(0.03, 0.045, 0.45, 8);
  const plantLeafGeo = new THREE.SphereGeometry(0.18, 10, 8);

  const plantPotsBatch = new InstanceCollector(plantPotGeo, plantPotMat, { castShadow: true, receiveShadow: true, colored: true });
  const plantRimsBatch = new InstanceCollector(plantRimGeo, plantPotMat, { colored: true });
  const plantSoilsBatch = new InstanceCollector(plantSoilGeo, plantSoilMat);
  const plantTrunksBatch = new InstanceCollector(plantTrunkGeo, plantStemMat, { castShadow: true, dynamic: true });
  const plantLeavesBatch = new InstanceCollector(plantLeafGeo, plantLeafMat, { colored: true, dynamic: true }); // castShadow: false

  const pivotMat = new THREE.Matrix4();
  const worldLeafMat = new THREE.Matrix4();

  for (let p = 0; p < plantSpots.length; p++) {
    const [px, pz, sc, pcol] = plantSpots[p];
    plantPotsBatch.add(composeMat(px, 0.2 * sc, pz, sc, sc, sc), pcol);
    plantRimsBatch.add(composeMat(px, 0.39 * sc, pz, sc, sc, sc, Math.PI / 2, 0, 0), pcol);
    plantSoilsBatch.add(composeMat(px, 0.385 * sc, pz, sc, sc, sc, -Math.PI / 2, 0, 0));

    const pivotY = 0.38 * sc;
    pivotMat.makeTranslation(px, pivotY, pz);

    const trunkLocalMat = composeMat(0, 0.22 * sc, 0, sc, sc, sc).clone();
    worldLeafMat.multiplyMatrices(pivotMat, trunkLocalMat);
    const trunkIdx = plantTrunksBatch.add(worldLeafMat);

    const leafOffset = plantLeavesBatch.matrices.length;
    const leafLocalMats = [];
    for (let i = 0; i < 8; i++) {
      const angle = (i / 8) * Math.PI * 2 + (i % 2) * 0.2;
      const tier = i % 2 === 0 ? 0.34 * sc : 0.56 * sc;
      const radius = i % 2 === 0 ? 0.22 * sc : 0.15 * sc;
      const localMat = composeMat(
        Math.cos(angle) * radius,
        tier,
        Math.sin(angle) * radius,
        sc * 1.25,
        sc * 0.32,
        sc * 0.85,
        0,
        -angle,
        i % 2 === 0 ? -0.35 : -0.15
      ).clone();
      leafLocalMats.push(localMat);
      worldLeafMat.multiplyMatrices(pivotMat, localMat);
      plantLeavesBatch.add(worldLeafMat, i % 2 === 0 ? 0x10b981 : 0x34d399);
    }
    const crownLocalMat = composeMat(0, 0.7 * sc, 0, sc * 0.95, sc * 0.45, sc * 0.95).clone();
    leafLocalMats.push(crownLocalMat);
    worldLeafMat.multiplyMatrices(pivotMat, crownLocalMat);
    plantLeavesBatch.add(worldLeafMat, 0x34d399);

    animRefs.plantSwayList.push({
      x: px,
      pivotY,
      z: pz,
      phase: px + pz,
      trunkIdx,
      trunkLocalMat,
      leafOffset,
      leafLocalMats,
    });
  }

  // ---------- Detailed Personalized Workstations (Batched Across All 9 Desks) ----------
  const roleList = Object.values(ROLE_VISUALS);
  const deskRefs = [];

  // Share identical done & failed monitor textures across all 9 desks (saves 16 canvases!)
  const sharedDoneTex = createMonitorTexture("done", "code", 0x34d399);
  const sharedFailedTex = createMonitorTexture("failed", "code", 0xfb7185);

  const deskWorldMat = new THREE.Matrix4();
  const chairWorldMat = new THREE.Matrix4();
  const chairLocalMat = new THREE.Matrix4().makeTranslation(0, 0, 0.68);
  const yAxis = new THREE.Vector3(0, 1, 0);

  DESK_SLOTS.forEach((slot, idx) => {
    const roleCfg = roleList[idx] || { color: 0x3b82f6, style: "code" };
    deskWorldMat.copy(composeMat(slot.x, 0, slot.z, 1, 1, 1, 0, slot.rotY, 0));
    chairWorldMat.multiplyMatrices(deskWorldMat, chairLocalMat);

    // Warm Oak Tabletop + sleek modesty trim
    oakShadowBoxes.add(composeMat(0, 0.72, 0, 1.88, 0.075, 0.96, 0, 0, 0, deskWorldMat));
    whiteNoShadowBoxes.add(composeMat(0, 0.56, -0.4, 1.66, 0.24, 0.04, 0, 0, 0, deskWorldMat));

    // Architectural metal legs + crossbars
    for (const lx of [-0.82, 0.82]) {
      for (const lz of [-0.38, 0.38]) {
        darkMetalShadowBoxes.add(composeMat(lx, 0.35, lz, 0.055, 0.7, 0.055, 0, 0, 0, deskWorldMat));
      }
      darkMetalNoShadowBoxes.add(composeMat(lx, 0.12, 0, 0.04, 0.04, 0.76, 0, 0, 0, deskWorldMat));
    }

    // Role-colored desk mat + Mechanical Keyboard + Mouse (no shadow)
    deskMatsBatch.add(composeMat(0, 0.763, 0.14, 0.92, 0.01, 0.4, 0, 0, 0, deskWorldMat), roleCfg.color);
    darkMetalNoShadowBoxes.add(composeMat(-0.06, 0.774, 0.14, 0.46, 0.022, 0.16, 0, 0, 0, deskWorldMat));
    whiteNoShadowBoxes.add(composeMat(0.28, 0.774, 0.15, 0.075, 0.022, 0.11, 0, 0, 0, deskWorldMat));

    // Monitor stand + primary wide monitor frame + secondary angled side monitor frame
    darkMetalNoShadowBoxes.add(composeMat(-0.14, 0.85, -0.24, 0.11, 0.2, 0.07, 0, 0, 0, deskWorldMat));
    darkMetalShadowBoxes.add(composeMat(-0.14, 1.07, -0.24, 0.84, 0.47, 0.045, 0, 0, 0, deskWorldMat));
    darkMetalShadowBoxes.add(composeMat(0.5, 1.03, -0.18, 0.46, 0.38, 0.04, 0, -0.34, 0, deskWorldMat));

    // Articulated Desk Lamp (bulb tinted per-desk via InstancedMesh color)
    lampBasesBatch.add(composeMat(-0.74, 0.77, -0.24, 1, 1, 1, 0, 0, 0, deskWorldMat));
    lampArmsBatch.add(composeMat(-0.74, 0.98, -0.22, 1, 1, 1, 0, 0, -0.18, deskWorldMat));
    lampHeadsBatch.add(composeMat(-0.66, 1.15, -0.18, 1, 1, 1, 0, 0, 0.45, deskWorldMat));
    lampBulbsBatch.add(composeMat(-0.64, 1.11, -0.18, 1, 1, 1, 0, 0, 0, deskWorldMat), LAMP_COLOR_IDLE);

    // Personalized desk props (mug, drawing tablet or notebook + sticky, mini succulent)
    mugsBatch.add(composeMat(0.68, 0.805, 0.22, 0.87, 0.86, 0.87, 0, 0, 0, deskWorldMat), roleCfg.color);
    if (roleCfg.style === "art") {
      darkMetalNoShadowBoxes.add(composeMat(-0.64, 0.768, 0.16, 0.32, 0.018, 0.22, 0, 0.15, 0, deskWorldMat));
    } else {
      whiteNoShadowBoxes.add(composeMat(-0.64, 0.768, 0.16, 0.24, 0.02, 0.3, 0, 0.18, 0, deskWorldMat));
      stickyNotesBatch.add(composeMat(-0.56, 0.782, 0.2, 0.09, 0.006, 0.09, 0, 0, 0, deskWorldMat));
    }
    if (idx % 2 === 0) {
      miniPotsBatch.add(composeMat(0.75, 0.8, -0.02, 1, 1, 1, 0, 0, 0, deskWorldMat));
      miniSuccsBatch.add(composeMat(0.75, 0.87, -0.02, 1, 1, 1, 0, 0, 0, deskWorldMat));
    }

    // Ergonomic Swivel Office Chair (5-star base, seat, back, stripe, armrests, post)
    whiteShadowBoxes.add(composeMat(0, 0.44, 0, 0.54, 0.08, 0.5, 0, 0, 0, chairWorldMat));
    whiteShadowBoxes.add(composeMat(0, 0.72, 0.22, 0.52, 0.54, 0.07, 0, 0, 0, chairWorldMat));
    chairStripesBatch.add(composeMat(0, 0.86, 0.22, 0.4, 0.08, 0.08, 0, 0, 0, chairWorldMat), roleCfg.color);
    darkMetalNoShadowBoxes.add(composeMat(-0.27, 0.58, 0.04, 0.05, 0.04, 0.3, 0, 0, 0, chairWorldMat));
    darkMetalNoShadowBoxes.add(composeMat(0.27, 0.58, 0.04, 0.05, 0.04, 0.3, 0, 0, 0, chairWorldMat));
    chairPostsBatch.add(composeMat(0, 0.22, 0, 1, 1, 1, 0, 0, 0, chairWorldMat));
    for (let k = 0; k < 5; k++) {
      const ang = (k / 5) * Math.PI * 2;
      darkMetalNoShadowBoxes.add(
        composeMat(Math.sin(ang) * 0.13, 0.04, Math.cos(ang) * 0.13, 0.04, 0.035, 0.28, 0, ang, 0, chairWorldMat)
      );
    }

    // Per-desk dynamic elements: merged dual-monitor screen + 3 working spark motes
    const deskGroup = new THREE.Group();
    deskGroup.position.set(slot.x, 0, slot.z);
    deskGroup.rotation.y = slot.rotY;

    const textures = {
      idle: createMonitorTexture("idle", roleCfg.style, roleCfg.color),
      working: createMonitorTexture("working", roleCfg.style, roleCfg.color),
      done: sharedDoneTex,
      failed: sharedFailedTex,
    };

    const screenMat = new THREE.MeshStandardMaterial({
      map: textures.idle,
      emissiveMap: textures.idle,
      emissive: 0xffffff,
      emissiveIntensity: 0.12,
      roughness: 0.22,
    });
    const dualScreenMesh = new THREE.Mesh(dualScreenGeo, screenMat);
    deskGroup.add(dualScreenMesh);

    // Floating data/spark motes (visible ONLY when working; castShadow: false)
    const deskMotes = [];
    for (let m = 0; m < 3; m++) {
      const mMat = new THREE.MeshBasicMaterial({ color: roleCfg.color, transparent: true, opacity: 0.0 });
      const mote = new THREE.Mesh(moteGeo, mMat);
      mote.position.set((m - 1) * 0.28, 1.45 + m * 0.16, -0.15);
      mote.visible = false;
      deskGroup.add(mote);
      deskMotes.push({ mesh: mote, mat: mMat, phase: m * 2.1 + idx });
    }

    officeGroup.add(deskGroup);

    const seatLocal = new THREE.Vector3(0, 0, 0.78);
    seatLocal.applyAxisAngle(yAxis, slot.rotY);
    const seatWorld = new THREE.Vector3(slot.x + seatLocal.x, 0, slot.z + seatLocal.z);

    deskRefs.push({
      group: deskGroup,
      screenMat,
      textures,
      deskMotes,
      lampBulbsInst: null,
      lampWorking: false,
      seatPos: seatWorld,
      faceYaw: slot.rotY + Math.PI,
      currentMode: "idle",
    });
  });

  // Finalize all instanced static batches into the scene
  wallBoxes.build(officeGroup);
  borderBars.build(officeGroup);
  woodSlats.build(officeGroup);
  darkMetalShadowBoxes.build(officeGroup);
  darkMetalNoShadowBoxes.build(officeGroup);
  oakShadowBoxes.build(officeGroup);
  whiteShadowBoxes.build(officeGroup);
  whiteNoShadowBoxes.build(officeGroup);
  metalNoShadowBoxes.build(officeGroup);
  sofaShadowBoxes.build(officeGroup);
  booksBatch.build(officeGroup);
  animRefs.serverLedsInst = ledsBatch.build(officeGroup);
  mugsBatch.build(officeGroup);
  stoolSeatsBatch.build(officeGroup);
  stoolPostsBatch.build(officeGroup);
  deskMatsBatch.build(officeGroup);
  chairStripesBatch.build(officeGroup);
  stickyNotesBatch.build(officeGroup);
  lampBasesBatch.build(officeGroup);
  lampArmsBatch.build(officeGroup);
  lampHeadsBatch.build(officeGroup);
  const lampBulbsInst = lampBulbsBatch.build(officeGroup);
  for (let i = 0; i < deskRefs.length; i++) {
    deskRefs[i].lampBulbsInst = lampBulbsInst;
  }
  miniPotsBatch.build(officeGroup);
  miniSuccsBatch.build(officeGroup);
  chairPostsBatch.build(officeGroup);

  plantPotsBatch.build(officeGroup);
  plantRimsBatch.build(officeGroup);
  plantSoilsBatch.build(officeGroup);
  animRefs.plantTrunksInst = plantTrunksBatch.build(officeGroup);
  animRefs.plantLeavesInst = plantLeavesBatch.build(officeGroup);

  scene.add(officeGroup);
  return { deskRefs, animRefs };
}

// ---------- Main 3D Studio Controller ----------

class AgentOffice3DController {
  constructor(canvasHostEl, overlayEl, onSelectAgent) {
    this.host = canvasHostEl;
    this.overlay = overlayEl;
    this.onSelectAgent = onSelectAgent;
    this.agents = new Map();
    this._agentList = [];
    this.selectedNodeId = null;
    this.clock = new THREE.Clock();
    this.raycaster = new THREE.Raycaster();
    this.pointer = new THREE.Vector2();

    // Lifecycle & visibility state
    this.disposed = false;
    this.paused = false;
    this._manualPaused = false;
    this._rafId = null;
    this._boundAnimate = (now) => this._animate(now);
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    this._inViewport = true;
    this._resizeObserver = null;
    this._intersectionObserver = null;

    // Soft idle frame-rate throttling state
    this._lastFrameTime = 0;
    this._activeUntilMs = (typeof performance !== "undefined" ? performance.now() : Date.now()) + 2000;
    this._isOrbiting = false;
    this._hasActiveAgents = true;
    this._lastTvKey = "";

    // Pre-allocated scratch objects (zero per-frame allocations)
    this._tmpVec = new THREE.Vector3();
    this._tmpPos = new THREE.Vector3();
    this._tmpScale = new THREE.Vector3(1, 1, 1);
    this._tmpEuler = new THREE.Euler();
    this._tmpQuat = new THREE.Quaternion();
    this._tmpMat1 = new THREE.Matrix4();
    this._tmpMat2 = new THREE.Matrix4();
    this._tmpColor = new THREE.Color();
    this._peerScratch = [];
    this._stepScratch = { x: 0, z: 0, vx: 0, vz: 0, arrived: false };
    this._goalScratch = { x: 0, z: 0 };

    // Cached host dimensions (updated only by ResizeObserver / resize())
    const rawW = typeof this.host.clientWidth === "number" ? this.host.clientWidth : 800;
    const rawH = typeof this.host.clientHeight === "number" ? this.host.clientHeight : 420;
    this._width = rawW;
    this._height = rawH;
    this._needsResizeSync = rawW <= 1 || rawH <= 1;

    const initW = Math.max(300, rawW || 800);
    const initH = Math.max(260, rawH || 420);

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x151e30);
    this.scene.fog = new THREE.Fog(0x151e30, 24, 46);

    this.camera = new THREE.PerspectiveCamera(40, initW / initH, 0.1, 100);
    this.camera.position.set(1.8, 6.2, 10.2);

    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "default" });
    this.renderer.setSize(initW, initH);
    this.renderer.setPixelRatio(Math.min((typeof window !== "undefined" && window.devicePixelRatio) || 1, 1.5));
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.18;
    this.host.innerHTML = "";
    this.host.appendChild(this.renderer.domElement);

    // Warm, inviting twilight architectural studio lighting (dark mode without gloom)
    const hemi = new THREE.HemisphereLight(0xe2e8f0, 0x1e293b, 1.38);
    this.scene.add(hemi);

    const sun = new THREE.DirectionalLight(0xfff1d6, 1.25);
    sun.position.set(-9, 14, 9);
    sun.castShadow = true;
    sun.shadow.mapSize.set(1024, 1024);
    sun.shadow.camera.near = 2;
    sun.shadow.camera.far = 38;
    sun.shadow.camera.left = -13;
    sun.shadow.camera.right = 13;
    sun.shadow.camera.top = 11;
    sun.shadow.camera.bottom = -11;
    sun.shadow.bias = -0.0004;
    this.scene.add(sun);

    // Soft cool twilight bounce from the left windows
    const windowFill = new THREE.DirectionalLight(0x7dd3fc, 0.62);
    windowFill.position.set(-12, 6, 0);
    this.scene.add(windowFill);

    // Warm golden ambient glow over the espresso bar & collaboration lounge
    const loungeGlow = new THREE.PointLight(0xffb86c, 2.4, 15, 1.4);
    loungeGlow.position.set(5.8, 3.0, -1.5);
    this.scene.add(loungeGlow);

    // Crisp overhead studio softbox over the main workstations
    const studioGlow = new THREE.PointLight(0xe0f2fe, 1.8, 18, 1.4);
    studioGlow.position.set(-1.2, 4.6, 0.4);
    this.scene.add(studioGlow);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this.controls.target.set(0, 0.75, -0.35);
    this.controls.minDistance = 5.2;
    this.controls.maxDistance = 24;
    this.controls.maxPolarAngle = Math.PI * 0.46;

    const env = buildOfficeEnvironment(this.scene);
    this.desks = env.deskRefs;
    this.animRefs = env.animRefs;
    this.navigator = new StudioNavigator();
    this._initAgents();
    this._bindEvents();
    this._syncAutoPause();
  }

  _nowMs() {
    return typeof performance !== "undefined" ? performance.now() : Date.now();
  }

  _markActive(durationMs = 1500) {
    const until = this._nowMs() + durationMs;
    if (until > this._activeUntilMs) this._activeUntilMs = until;
    this._lastFrameTime = 0;
  }

  _shouldRun() {
    return (
      !this.disposed &&
      !this._manualPaused &&
      !this._docHidden &&
      this._inViewport &&
      this._width > 1 &&
      this._height > 1
    );
  }

  _stopLoop() {
    this.paused = true;
    if (this._rafId !== null) {
      cancelAnimationFrame(this._rafId);
      this._rafId = null;
    }
  }

  _startLoop() {
    if (this.disposed) return;
    this.paused = false;
    this.clock.getDelta(); // Reset delta so resumed frame has zero dt jump
    this._markActive(1200);
    if (this._rafId === null) {
      this._rafId = requestAnimationFrame(this._boundAnimate);
    }
  }

  _syncAutoPause() {
    if (this._shouldRun()) {
      if (this.paused || this._rafId === null) {
        this._startLoop();
      }
    } else {
      this._stopLoop();
    }
  }

  pause() {
    this._manualPaused = true;
    this._stopLoop();
  }

  resume() {
    if (this.disposed) return;
    this._manualPaused = false;
    if (this._shouldRun()) {
      this._startLoop();
    }
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    this._stopLoop();

    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
      this._resizeObserver = null;
    }
    if (this._intersectionObserver) {
      this._intersectionObserver.disconnect();
      this._intersectionObserver = null;
    }

    if (typeof window !== "undefined" && this._onResize) {
      window.removeEventListener("resize", this._onResize);
    }
    if (typeof document !== "undefined" && this._onVisibilityChange) {
      document.removeEventListener("visibilitychange", this._onVisibilityChange);
    }

    const domEl = this.renderer && this.renderer.domElement;
    if (domEl) {
      if (this._onPointerDown) domEl.removeEventListener("pointerdown", this._onPointerDown);
      if (this._onPointerUp) domEl.removeEventListener("pointerup", this._onPointerUp);
      if (this._onWheel) domEl.removeEventListener("wheel", this._onWheel);
    }

    if (this.controls) {
      if (this._onControlsStart) this.controls.removeEventListener("start", this._onControlsStart);
      if (this._onControlsChange) this.controls.removeEventListener("change", this._onControlsChange);
      if (this._onControlsEnd) this.controls.removeEventListener("end", this._onControlsEnd);
      this.controls.dispose();
    }

    // Deduplicated GPU resource disposal across scene + inactive monitor & TV textures
    const geometries = new Set();
    const materials = new Set();
    const textures = new Set();

    const collectMaterial = (mat) => {
      if (!mat) return;
      materials.add(mat);
      for (const key in mat) {
        const val = mat[key];
        if (val && val.isTexture) textures.add(val);
      }
    };

    if (this.scene) {
      this.scene.traverse((obj) => {
        if (obj.geometry) geometries.add(obj.geometry);
        if (Array.isArray(obj.material)) {
          for (let i = 0; i < obj.material.length; i++) collectMaterial(obj.material[i]);
        } else if (obj.material) {
          collectMaterial(obj.material);
        }
        if (obj.isInstancedMesh && typeof obj.dispose === "function") {
          obj.dispose();
        }
      });
    }

    if (this.desks) {
      for (let i = 0; i < this.desks.length; i++) {
        const texMap = this.desks[i].textures;
        if (texMap) {
          for (const tex of Object.values(texMap)) {
            if (tex && tex.isTexture) textures.add(tex);
          }
        }
      }
    }
    if (this.animRefs && this.animRefs.wallTv && this.animRefs.wallTv.tex) {
      textures.add(this.animRefs.wallTv.tex);
    }

    for (const tex of textures) tex.dispose();
    for (const mat of materials) mat.dispose();
    for (const geo of geometries) geo.dispose();

    if (this.renderer) {
      this.renderer.dispose();
      if (domEl && domEl.parentNode === this.host) {
        this.host.removeChild(domEl);
      }
    }

    for (let i = 0; i < this._agentList.length; i++) {
      const ag = this._agentList[i];
      if (ag.labelEl) {
        if (ag._onLabelClick) ag.labelEl.removeEventListener("click", ag._onLabelClick);
        if (ag.labelEl.parentNode) ag.labelEl.parentNode.removeChild(ag.labelEl);
      }
    }
    if (this.overlay) this.overlay.innerHTML = "";
    this.agents.clear();
    this._agentList.length = 0;
    this._peerScratch.length = 0;
  }

  _rebuildAgentList() {
    this._agentList.length = 0;
    for (const ag of this.agents.values()) {
      this._agentList.push(ag);
    }
  }

  _setAgentGoal(ag, gx, gz, faceYaw, poiAction) {
    let sx = gx;
    let sz = gz;
    if (!isPointClear(gx, gz, this.navigator.obstacles, AGENT_RADIUS)) {
      this._goalScratch.x = gx;
      this._goalScratch.z = gz;
      resolveStaticCollisions(this._goalScratch, this.navigator.obstacles, AGENT_RADIUS + 0.02, undefined, this._goalScratch);
      sx = this._goalScratch.x;
      sz = this._goalScratch.z;
    }
    ag.target.set(sx, 0, sz);
    if (faceYaw !== undefined) ag.targetFaceYaw = faceYaw;
    if (poiAction !== undefined) ag.poiAction = poiAction;
    ag.path = this.navigator.findPath(ag.parts.root.position.x, ag.parts.root.position.z, sx, sz);
    ag.stuckTimer = 0;
    this._hasActiveAgents = true;
    this._markActive(1000);
  }

  _initAgents() {
    const roleEntries = Object.entries(ROLE_VISUALS);
    this.charRig = createInstancedCharacterRig(this.scene, roleEntries);

    for (let idx = 0; idx < roleEntries.length; idx++) {
      const [roleKey, cfg] = roleEntries[idx];
      const parts = createCharacterBones();
      const startPoi = STUDIO_POIS[idx % STUDIO_POIS.length];
      parts.root.position.copy(startPoi.pos);
      parts.root.rotation.y = startPoi.faceYaw;

      const labelEl = document.createElement("button");
      labelEl.type = "button";
      labelEl.className = "office3d-bubble";
      labelEl.innerHTML = `<span class="o3d-dot"></span><span class="o3d-name">${cfg.label}</span><span class="o3d-task"></span>`;
      const taskEl = labelEl.querySelector(".o3d-task");
      const onLabelClick = (ev) => {
        ev.stopPropagation();
        this._handleAgentPick(roleKey);
      };
      labelEl.addEventListener("click", onLabelClick);
      this.overlay.appendChild(labelEl);

      const hatAssign = this.charRig.hatAssignments[idx];
      this.agents.set(roleKey, {
        index: idx,
        roleKey,
        cfg,
        parts,
        hatInst: hatAssign.inst,
        hatSlot: hatAssign.slot,
        labelEl,
        taskEl,
        _onLabelClick: onLabelClick,
        _lastClassName: "office3d-bubble",
        _lastTaskText: "",
        _lastSx: NaN,
        _lastSy: NaN,
        _lastVis: null,
        status: "idle",
        primaryNode: null,
        isSelected: false,
        deskIdx: cfg.desk % this.desks.length,
        target: startPoi.pos.clone(),
        path: [],
        stuckTimer: 0,
        targetFaceYaw: startPoi.faceYaw,
        poiAction: startPoi.action,
        wanderTimer: 2.0 + idx * 0.9,
        bobPhase: idx * 1.15,
        blinkTimer: 1.5 + Math.random() * 4.0,
      });
    }

    this._rebuildAgentList();
    this._syncCharacterInstances(0);
  }

  _bindEvents() {
    this._onResize = () => this.resize();
    window.addEventListener("resize", this._onResize);

    if (typeof document !== "undefined") {
      this._onVisibilityChange = () => {
        this._docHidden = Boolean(document.hidden);
        this._syncAutoPause();
      };
      document.addEventListener("visibilitychange", this._onVisibilityChange);
    }

    if (typeof ResizeObserver !== "undefined") {
      this._resizeObserver = new ResizeObserver((entries) => {
        const entry = entries[entries.length - 1];
        if (!entry) return;
        const cr = entry.contentRect;
        this._applySize(Math.round(cr.width), Math.round(cr.height));
      });
      this._resizeObserver.observe(this.host);
    }

    if (typeof IntersectionObserver !== "undefined") {
      this._intersectionObserver = new IntersectionObserver(
        (entries) => {
          const entry = entries[entries.length - 1];
          if (!entry) return;
          this._inViewport = Boolean(entry.isIntersecting);
          this._syncAutoPause();
        },
        { threshold: 0 }
      );
      this._intersectionObserver.observe(this.host);
    }

    this._onControlsStart = () => {
      this._isOrbiting = true;
      this._markActive(1500);
    };
    this._onControlsChange = () => {
      this._markActive(900);
    };
    this._onControlsEnd = () => {
      this._isOrbiting = false;
      this._markActive(1200);
    };
    this.controls.addEventListener("start", this._onControlsStart);
    this.controls.addEventListener("change", this._onControlsChange);
    this.controls.addEventListener("end", this._onControlsEnd);

    let downX = 0;
    let downY = 0;
    const domEl = this.renderer.domElement;

    this._onPointerDown = (ev) => {
      downX = ev.clientX;
      downY = ev.clientY;
      this._markActive(1500);
    };
    this._onWheel = () => {
      this._markActive(1500);
    };
    this._onPointerUp = (ev) => {
      this._markActive(1200);
      const dist = Math.hypot(ev.clientX - downX, ev.clientY - downY);
      if (dist > 6) return;
      const rect = domEl.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      this.pointer.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
      this.pointer.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
      this.raycaster.setFromCamera(this.pointer, this.camera);

      // Refresh bounding spheres of animated instanced character meshes on click
      const pickMeshes = this.charRig.pickMeshes;
      for (let i = 0; i < pickMeshes.length; i++) {
        pickMeshes[i].computeBoundingSphere();
      }
      const hits = this.raycaster.intersectObjects(pickMeshes, false);
      if (hits.length) {
        const hit = hits[0];
        if (typeof hit.instanceId === "number") {
          const stride = hit.object.userData.pickStride || 1;
          const agIdx = Math.floor(hit.instanceId / stride);
          const ag = this._agentList[agIdx];
          if (ag) this._handleAgentPick(ag.roleKey);
        }
      }
    };

    domEl.addEventListener("pointerdown", this._onPointerDown);
    domEl.addEventListener("pointerup", this._onPointerUp);
    domEl.addEventListener("wheel", this._onWheel, { passive: true });
  }

  _handleAgentPick(roleKey) {
    const ag = this.agents.get(roleKey);
    if (!ag) return;
    this._markActive(1200);
    if (ag.primaryNode && typeof this.onSelectAgent === "function") {
      this.onSelectAgent(ag.primaryNode.id, roleKey);
    } else if (typeof this.onSelectAgent === "function") {
      this.onSelectAgent(null, roleKey);
    }
  }

  resetCamera() {
    if (this.disposed) return;
    this.camera.position.set(1.8, 6.2, 10.2);
    this.controls.target.set(0, 0.75, -0.35);
    this.controls.update();
    this._markActive(1500);
  }

  _applySize(rawW, rawH) {
    if (this.disposed) return;
    const prevW = this._width;
    const prevH = this._height;
    this._width = rawW;
    this._height = rawH;

    if (rawW <= 1 || rawH <= 1) {
      this._needsResizeSync = true;
      this._syncAutoPause();
      return;
    }

    if (rawW !== prevW || rawH !== prevH || this._needsResizeSync) {
      this._needsResizeSync = false;
      this.camera.aspect = rawW / rawH;
      this.camera.updateProjectionMatrix();
      this.renderer.setSize(rawW, rawH);
      for (let i = 0; i < this._agentList.length; i++) {
        const ag = this._agentList[i];
        ag._lastSx = NaN;
        ag._lastSy = NaN;
      }
      this._markActive(1000);
    }
    this._syncAutoPause();
  }

  resize() {
    if (this.disposed) return;
    const rawW = typeof this.host.clientWidth === "number" ? this.host.clientWidth : 800;
    const rawH = typeof this.host.clientHeight === "number" ? this.host.clientHeight : 420;
    this._applySize(rawW, rawH);
  }

  updateFromState(data, selectedNodeId) {
    if (this.disposed) return;
    const selectionChanged = this.selectedNodeId !== selectedNodeId;
    this.selectedNodeId = selectedNodeId;
    const nodes = (data && data.nodes) || [];
    const byRole = new Map();

    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      let rk = n.role_key || "";
      if (!rk && (n.id === "PRODUCT-MANAGER" || n.id === "PR-SPEC")) rk = "product-manager";
      if (!rk) continue;
      let list = byRole.get(rk);
      if (!list) {
        list = [];
        byRole.set(rk, list);
      }
      list.push(n);
    }

    const priority = { running: 5, failed: 4, ready: 3, completed: 2, merged: 2, blocked: 1, pending: 0 };
    let workingCount = 0;
    let doneCount = 0;

    for (let i = 0; i < nodes.length; i++) {
      const st = nodes[i].status;
      if (st === "running") workingCount++;
      if (st === "completed" || st === "merged") doneCount++;
    }

    // Memoized wall dashboard TV update (skips 2D redraw + GPU upload when unchanged)
    let stateChanged = selectionChanged;
    if (this.animRefs && this.animRefs.wallTv && data && data.project) {
      const title = data.project.display_name || data.project.name || "AGENT STUDIO";
      const ver = data.project.version || "STANDBY";
      const activeLabel = workingCount > 0 ? "LIVE" : "STANDBY";
      const tvKey = `${title}|${ver}|${workingCount}|${doneCount}|${nodes.length}|${activeLabel}`;
      if (tvKey !== this._lastTvKey) {
        this._lastTvKey = tvKey;
        this.animRefs.wallTv.draw(title, ver, workingCount, doneCount, nodes.length);
        stateChanged = true;
      }
    }

    let lampColorDirty = false;
    let lampInst = null;

    for (let i = 0; i < this._agentList.length; i++) {
      const ag = this._agentList[i];
      const list = byRole.get(ag.roleKey);
      let best = null;
      if (list && list.length) {
        best = list[0];
        let bestPrio = priority[best.status] || 0;
        for (let k = 1; k < list.length; k++) {
          const p = priority[list[k].status] || 0;
          if (p > bestPrio) {
            bestPrio = p;
            best = list[k];
          }
        }
      }
      ag.primaryNode = best;

      const prevStatus = ag.status;
      if (!best) {
        ag.status = "idle";
      } else if (best.status === "running") {
        ag.status = "working";
      } else if (best.status === "failed") {
        ag.status = "failed";
      } else if (best.status === "completed" || best.status === "merged") {
        ag.status = "done";
      } else if (best.status === "ready") {
        ag.status = "ready";
      } else {
        ag.status = "idle";
      }

      if (prevStatus !== ag.status) stateChanged = true;

      // Desk monitor texture & lamp glow reflect live status
      const desk = this.desks[ag.deskIdx];
      if (desk) {
        const mode =
          ag.status === "working"
            ? "working"
            : ag.status === "done"
              ? "done"
              : ag.status === "failed"
                ? "failed"
                : "idle";
        if (desk.currentMode !== mode) {
          desk.currentMode = mode;
          const tex = desk.textures[mode] || desk.textures.idle;
          desk.screenMat.map = tex;
          desk.screenMat.emissiveMap = tex;
          desk.screenMat.needsUpdate = true;
        }
        desk.screenMat.emissiveIntensity =
          mode === "working" ? 1.0 : mode === "failed" ? 0.85 : mode === "done" ? 0.65 : 0.36;

        const isLampWorking = mode === "working";
        if (desk.lampWorking !== isLampWorking && desk.lampBulbsInst) {
          desk.lampWorking = isLampWorking;
          this._tmpColor.setHex(isLampWorking ? LAMP_COLOR_WORKING : LAMP_COLOR_IDLE);
          desk.lampBulbsInst.setColorAt(ag.deskIdx, this._tmpColor);
          lampColorDirty = true;
          lampInst = desk.lampBulbsInst;
        }
      }

      // Dirty-checked floating bubble badge text & className
      const isSel = Boolean(best && best.id === selectedNodeId);
      ag.isSelected = isSel;
      const nextClass = `office3d-bubble status-${ag.status}${isSel ? " is-selected" : ""}`;
      if (nextClass !== ag._lastClassName) {
        ag._lastClassName = nextClass;
        ag.labelEl.className = nextClass;
      }

      let nextTask = "";
      if (best && (ag.status === "working" || ag.status === "failed" || isSel)) {
        const substeps = best.substeps || [];
        let activeSub = null;
        for (let s = 0; s < substeps.length; s++) {
          if (substeps[s].status === "running") {
            activeSub = substeps[s];
            break;
          }
        }
        nextTask =
          ag.status === "working"
            ? activeSub
              ? `${best.id} · ${activeSub.label}`
              : `${best.id} · Working`
            : ag.status === "failed"
              ? `${best.id} !`
              : best.id;
      } else if (best && ag.status === "done") {
        nextTask = "✓";
      }
      if (nextTask !== ag._lastTaskText) {
        ag._lastTaskText = nextTask;
        ag.taskEl.textContent = nextTask;
      }

      if ((ag.status === "working" || ag.status === "failed") && prevStatus !== ag.status && desk) {
        this._setAgentGoal(ag, desk.seatPos.x, desk.seatPos.z, desk.faceYaw, "desk");
      }
    }

    if (lampColorDirty && lampInst && lampInst.instanceColor) {
      lampInst.instanceColor.needsUpdate = true;
    }

    if (workingCount > 0) {
      this._hasActiveAgents = true;
    }
    if (stateChanged) {
      this._markActive(1500);
    }
  }

  _syncCharacterInstances(t) {
    const rig = this.charRig;
    const agentArr = this._agentList;
    let selectedAg = null;

    for (let i = 0; i < agentArr.length; i++) {
      const ag = agentArr[i];
      const p = ag.parts;
      p.root.updateMatrixWorld(true);

      rig.torsoInst.setMatrixAt(i, p.root.matrixWorld);
      rig.badgeInst.setMatrixAt(i, p.root.matrixWorld);
      rig.headInst.setMatrixAt(i, p.headGroup.matrixWorld);
      rig.cheeksInst.setMatrixAt(i, p.headGroup.matrixWorld);
      rig.smilesInst.setMatrixAt(i, p.headGroup.matrixWorld);
      rig.eyeWhiteInst.setMatrixAt(i, p.eyeGroup.matrixWorld);
      rig.eyePupilInst.setMatrixAt(i, p.eyeGroup.matrixWorld);

      const limbBase = i * 2;
      rig.armsInst.setMatrixAt(limbBase, p.leftArm.matrixWorld);
      rig.armsInst.setMatrixAt(limbBase + 1, p.rightArm.matrixWorld);
      rig.legLimbsInst.setMatrixAt(limbBase, p.leftLeg.matrixWorld);
      rig.legLimbsInst.setMatrixAt(limbBase + 1, p.rightLeg.matrixWorld);
      rig.shoesInst.setMatrixAt(limbBase, p.leftLeg.matrixWorld);
      rig.shoesInst.setMatrixAt(limbBase + 1, p.rightLeg.matrixWorld);

      if (ag.hatInst) {
        ag.hatInst.setMatrixAt(ag.hatSlot, p.headGroup.matrixWorld);
      }

      if (ag.isSelected) selectedAg = ag;
    }

    const dynInsts = rig.allDynamicInsts;
    for (let i = 0; i < dynInsts.length; i++) {
      dynInsts[i].instanceMatrix.needsUpdate = true;
    }

    // Update single shared floor selection halo
    if (selectedAg) {
      rig.selectRing.visible = true;
      rig.selectRing.position.set(selectedAg.parts.root.position.x, 0.025, selectedAg.parts.root.position.z);
      rig.ringMat.color.setHex(selectedAg.cfg.color);
      rig.ringMat.opacity = 0.55 + Math.sin(t * 4.5) * 0.2;
      const rs = 1.0 + Math.sin(t * 4.5) * 0.06;
      rig.selectRing.scale.set(rs, rs, 1);
    } else if (rig.selectRing.visible) {
      rig.selectRing.visible = false;
    }
  }

  _animate(now) {
    this._rafId = null;
    if (this.disposed || this.paused || this._width <= 1 || this._height <= 1) {
      this.paused = true;
      return;
    }

    this._rafId = requestAnimationFrame(this._boundAnimate);

    const ts = typeof now === "number" ? now : this._nowMs();
    const isIdle = !this._isOrbiting && !this._hasActiveAgents && ts >= this._activeUntilMs;
    if (isIdle && ts - this._lastFrameTime < IDLE_FRAME_INTERVAL_MS) {
      return;
    }
    this._lastFrameTime = ts;

    const dt = Math.min(0.06, this.clock.getDelta());
    const t = this.clock.elapsedTime;
    const w = this._width;
    const h = this._height;

    this.controls.update();
    this.camera.updateMatrixWorld();

    // 1. Ambient Studio Life (blinking server LEDs, rising espresso steam, swaying plants)
    const animRefs = this.animRefs;
    if (animRefs) {
      if (animRefs.serverLedsInst) {
        let ledDirty = false;
        const leds = animRefs.serverLeds;
        for (let i = 0; i < leds.length; i++) {
          const led = leds[i];
          const lit = Math.sin(t * 5.2 + led.phase) > -0.2;
          if (lit !== led.wasLit) {
            led.wasLit = lit;
            this._tmpColor.setHex(lit ? led.baseColor : 0x1e293b);
            animRefs.serverLedsInst.setColorAt(led.idx, this._tmpColor);
            ledDirty = true;
          }
        }
        if (ledDirty && animRefs.serverLedsInst.instanceColor) {
          animRefs.serverLedsInst.instanceColor.needsUpdate = true;
        }
      }

      const puffs = animRefs.steamPuffs;
      for (let i = 0; i < puffs.length; i++) {
        const sp = puffs[i];
        const cycle = (t * 0.55 + sp.phase) % 1.0;
        sp.mesh.position.set(
          sp.basePos.x + Math.sin(t * 2.4 + sp.phase) * 0.06,
          sp.basePos.y + cycle * 0.65,
          sp.basePos.z + Math.cos(t * 1.8 + sp.phase) * 0.04
        );
        const s = 0.65 + cycle * 1.1;
        sp.mesh.scale.set(s, s, s);
        sp.mat.opacity = Math.sin(cycle * Math.PI) * 0.38;
      }

      if (animRefs.plantTrunksInst && animRefs.plantLeavesInst) {
        const plants = animRefs.plantSwayList;
        this._tmpScale.set(1, 1, 1);
        for (let p = 0; p < plants.length; p++) {
          const pl = plants[p];
          this._tmpEuler.set(Math.cos(t * 0.85 + pl.phase) * 0.02, 0, Math.sin(t * 1.1 + pl.phase) * 0.028);
          this._tmpQuat.setFromEuler(this._tmpEuler);
          this._tmpPos.set(pl.x, pl.pivotY, pl.z);
          this._tmpMat1.compose(this._tmpPos, this._tmpQuat, this._tmpScale);

          this._tmpMat2.multiplyMatrices(this._tmpMat1, pl.trunkLocalMat);
          animRefs.plantTrunksInst.setMatrixAt(pl.trunkIdx, this._tmpMat2);

          const leaves = pl.leafLocalMats;
          for (let li = 0; li < leaves.length; li++) {
            this._tmpMat2.multiplyMatrices(this._tmpMat1, leaves[li]);
            animRefs.plantLeavesInst.setMatrixAt(pl.leafOffset + li, this._tmpMat2);
          }
        }
        animRefs.plantTrunksInst.instanceMatrix.needsUpdate = true;
        animRefs.plantLeavesInst.instanceMatrix.needsUpdate = true;
      }
    }

    const agentArr = this._agentList;
    const peers = this._peerScratch;
    const stepScratch = this._stepScratch;
    const tmpVec = this._tmpVec;
    let anyActiveAgent = false;

    // 2. Agents Movement, Typing, POI Activities & Social Interactions
    for (let ai = 0; ai < agentArr.length; ai++) {
      const ag = agentArr[ai];
      const root = ag.parts.root;
      const desk = this.desks[ag.deskIdx];

      // Natural periodic eye blinking
      ag.blinkTimer -= dt;
      if (ag.blinkTimer <= 0) {
        ag.blinkTimer = 2.4 + Math.random() * 4.2;
      }
      ag.parts.eyeGroup.scale.y = ag.blinkTimer < 0.11 ? 0.12 : 1.0;

      // Desk floating spark motes (visible ONLY when working -> 0 draw calls when idle)
      if (desk && desk.deskMotes) {
        const isWorking = ag.status === "working";
        const motes = desk.deskMotes;
        for (let mi = 0; mi < motes.length; mi++) {
          const m = motes[mi];
          if (isWorking) {
            m.mesh.visible = true;
            const cyc = (t * 0.7 + m.phase) % 1.0;
            m.mesh.position.y = 1.35 + cyc * 0.72;
            m.mesh.rotation.y = t * 2.4 + m.phase;
            m.mat.opacity = Math.sin(cyc * Math.PI) * 0.72;
          } else if (m.mesh.visible) {
            m.mesh.visible = false;
            m.mat.opacity = 0.0;
          }
        }
      }

      if (ag.status === "working" || ag.status === "failed") {
        anyActiveAgent = true;
        if (desk && ag.target.distanceToSquared(desk.seatPos) > 0.12 * 0.12) {
          this._setAgentGoal(ag, desk.seatPos.x, desk.seatPos.z, desk.faceYaw, "desk");
        }
      } else {
        ag.wanderTimer -= dt;
        if (ag.wanderTimer <= 0) {
          ag.wanderTimer = 4.5 + Math.random() * 5.5;
          let gx = ag.target.x;
          let gz = ag.target.z;
          let fy = ag.targetFaceYaw;
          let act = ag.poiAction;
          if (ag.status === "ready" && Math.random() < 0.55 && desk) {
            gx = desk.seatPos.x + (Math.random() - 0.5) * 0.7;
            gz = desk.seatPos.z + (Math.random() - 0.5) * 0.5;
            fy = desk.faceYaw;
            act = "ready";
          } else {
            let chosen = STUDIO_POIS[Math.floor(Math.random() * STUDIO_POIS.length)];
            for (let tries = 0; tries < 5; tries++) {
              const cand = STUDIO_POIS[Math.floor(Math.random() * STUDIO_POIS.length)];
              let crowded = false;
              for (let oi = 0; oi < agentArr.length; oi++) {
                const other = agentArr[oi];
                if (other !== ag && other.target.distanceToSquared(cand.pos) < 0.75 * 0.75) {
                  crowded = true;
                  break;
                }
              }
              if (!crowded) {
                chosen = cand;
                break;
              }
            }
            gx = chosen.pos.x + (Math.random() - 0.5) * 0.32;
            gz = chosen.pos.z + (Math.random() - 0.5) * 0.32;
            fy = chosen.faceYaw;
            act = chosen.action;
          }
          this._setAgentGoal(ag, gx, gz, fy, act);
        }
      }

      const distToGoal = Math.hypot(ag.target.x - root.position.x, ag.target.z - root.position.z);
      if (distToGoal > 0.09) {
        anyActiveAgent = true;
        if (!ag.path || !ag.path.length) {
          ag.path = this.navigator.findPath(root.position.x, root.position.z, ag.target.x, ag.target.z);
        }
        peers.length = 0;
        for (let pi = 0; pi < agentArr.length; pi++) {
          const other = agentArr[pi];
          if (other !== ag) peers.push(other.parts.root.position);
        }
        const speed = ag.status === "working" ? 2.6 : 1.95;
        const stepRes = this.navigator.stepAgent(root.position, ag.path, peers, speed, dt, stepScratch);
        const moved = Math.hypot(stepRes.vx, stepRes.vz);
        root.position.x = stepRes.x;
        root.position.z = stepRes.z;

        if (moved < speed * dt * 0.12 && !stepRes.arrived) {
          ag.stuckTimer += dt;
          if (ag.stuckTimer > 1.2) {
            ag.path = this.navigator.findPath(root.position.x, root.position.z, ag.target.x, ag.target.z);
            ag.stuckTimer = 0;
          }
        } else {
          ag.stuckTimer = 0;
        }

        if (moved > 1e-4) {
          const desiredYaw = Math.atan2(stepRes.vx, stepRes.vz);
          let diff = desiredYaw - root.rotation.y;
          while (diff > Math.PI) diff -= Math.PI * 2;
          while (diff < -Math.PI) diff += Math.PI * 2;
          root.rotation.y += diff * Math.min(1, dt * 8.5);
        }

        const swing = Math.sin(t * 10.5 + ag.bobPhase) * 0.55;
        ag.parts.leftLeg.rotation.x = swing;
        ag.parts.rightLeg.rotation.x = -swing;
        ag.parts.leftArm.rotation.x = -swing * 0.8;
        ag.parts.rightArm.rotation.x = swing * 0.8;
        ag.parts.leftArm.rotation.z = 0;
        ag.parts.rightArm.rotation.z = 0;
        root.position.y = Math.abs(Math.sin(t * 10.5 + ag.bobPhase)) * 0.065;
      } else if (ag.status === "working") {
        let diff = desk.faceYaw - root.rotation.y;
        while (diff > Math.PI) diff -= Math.PI * 2;
        while (diff < -Math.PI) diff += Math.PI * 2;
        root.rotation.y += diff * Math.min(1, dt * 8);
        root.position.y = -0.14;
        ag.parts.leftLeg.rotation.x = -Math.PI * 0.42;
        ag.parts.rightLeg.rotation.x = -Math.PI * 0.42;
        ag.parts.leftArm.rotation.x = -1.08 + Math.sin(t * 15 + ag.bobPhase) * 0.16;
        ag.parts.rightArm.rotation.x = -1.08 + Math.cos(t * 15 + ag.bobPhase) * 0.16;
        ag.parts.leftArm.rotation.z = 0.08;
        ag.parts.rightArm.rotation.z = -0.08;
        ag.parts.headGroup.rotation.y = Math.sin(t * 2.0 + ag.bobPhase) * 0.22;
        ag.parts.headGroup.rotation.x = 0.06 + Math.sin(t * 4.0 + ag.bobPhase) * 0.03;
      } else if (ag.status === "failed") {
        let diff = desk.faceYaw - root.rotation.y;
        while (diff > Math.PI) diff -= Math.PI * 2;
        while (diff < -Math.PI) diff += Math.PI * 2;
        root.rotation.y += diff * Math.min(1, dt * 8);
        root.position.y = -0.14;
        ag.parts.leftLeg.rotation.x = -Math.PI * 0.42;
        ag.parts.rightLeg.rotation.x = -Math.PI * 0.42;
        ag.parts.leftArm.rotation.x = -0.5;
        ag.parts.rightArm.rotation.x = -0.5;
        ag.parts.headGroup.rotation.y = Math.sin(t * 7.0 + ag.bobPhase) * 0.24;
      } else {
        let desiredYaw = ag.targetFaceYaw;
        let chatting = false;
        for (let oi = 0; oi < agentArr.length; oi++) {
          const other = agentArr[oi];
          if (other === ag || other.status === "working" || other.status === "failed") continue;
          if (root.position.distanceToSquared(other.parts.root.position) < 2.2 * 2.2) {
            desiredYaw = Math.atan2(
              other.parts.root.position.x - root.position.x,
              other.parts.root.position.z - root.position.z
            );
            chatting = true;
            break;
          }
        }
        let diff = desiredYaw - root.rotation.y;
        while (diff > Math.PI) diff -= Math.PI * 2;
        while (diff < -Math.PI) diff += Math.PI * 2;
        root.rotation.y += diff * Math.min(1, dt * 5);

        ag.parts.leftLeg.rotation.x *= 0.85;
        ag.parts.rightLeg.rotation.x *= 0.85;

        if (ag.status === "done") {
          root.position.y = Math.abs(Math.sin(t * 4.2 + ag.bobPhase)) * 0.09;
          ag.parts.leftArm.rotation.x *= 0.85;
          ag.parts.rightArm.rotation.x = -0.35 + Math.sin(t * 5.0 + ag.bobPhase) * 0.35;
          ag.parts.rightArm.rotation.z = -0.45 + Math.sin(t * 6.0 + ag.bobPhase) * 0.25;
          ag.parts.headGroup.rotation.y = Math.sin(t * 1.6 + ag.bobPhase) * 0.22;
        } else if (ag.poiAction === "board") {
          root.position.y = Math.sin(t * 2.2 + ag.bobPhase) * 0.015;
          ag.parts.rightArm.rotation.x = -1.15 + Math.sin(t * 3.0 + ag.bobPhase) * 0.18;
          ag.parts.leftArm.rotation.x *= 0.85;
          ag.parts.headGroup.rotation.y = Math.sin(t * 1.4 + ag.bobPhase) * 0.28;
        } else if (chatting) {
          root.position.y = Math.abs(Math.sin(t * 3.2 + ag.bobPhase)) * 0.03;
          ag.parts.leftArm.rotation.x = -0.45 + Math.sin(t * 4.5 + ag.bobPhase) * 0.22;
          ag.parts.rightArm.rotation.x = -0.45 + Math.cos(t * 4.5 + ag.bobPhase) * 0.22;
          ag.parts.headGroup.rotation.x = Math.sin(t * 4.0 + ag.bobPhase) * 0.08;
          ag.parts.headGroup.rotation.y = Math.sin(t * 1.5 + ag.bobPhase) * 0.15;
        } else {
          root.position.y = Math.sin(t * 2.0 + ag.bobPhase) * 0.015;
          ag.parts.leftArm.rotation.x *= 0.85;
          ag.parts.rightArm.rotation.x *= 0.85;
          ag.parts.leftArm.rotation.z *= 0.85;
          ag.parts.rightArm.rotation.z *= 0.85;
          ag.parts.headGroup.rotation.y = Math.sin(t * 1.3 + ag.bobPhase) * 0.28;
          ag.parts.headGroup.rotation.x = 0;
        }
      }

      // Project 3D head position -> 2D overlay speech bubble (0.5px quantized dirty check)
      tmpVec.set(root.position.x, root.position.y + 1.88, root.position.z);
      tmpVec.project(this.camera);
      const visible = tmpVec.z <= 1;
      if (!visible) {
        if (ag._lastVis !== false) {
          ag._lastVis = false;
          ag.labelEl.style.display = "none";
        }
      } else {
        const sx = Math.round((tmpVec.x * 0.5 + 0.5) * w * 2) * 0.5;
        const sy = Math.round((-tmpVec.y * 0.5 + 0.5) * h * 2) * 0.5;
        if (ag._lastVis !== true) {
          ag._lastVis = true;
          ag.labelEl.style.display = "";
        }
        if (sx !== ag._lastSx || sy !== ag._lastSy) {
          ag._lastSx = sx;
          ag._lastSy = sy;
          ag.labelEl.style.transform = `translate(-50%, -100%) translate(${sx}px, ${sy}px)`;
        }
      }
    }

    this._hasActiveAgents = anyActiveAgent;
    this._syncCharacterInstances(t);

    this.renderer.render(this.scene, this.camera);
  }
}

window.createAgentOffice3D = (canvasHostEl, overlayEl, onSelectAgent) =>
  new AgentOffice3DController(canvasHostEl, overlayEl, onSelectAgent);

window.dispatchEvent(new CustomEvent("office3d-ready"));
