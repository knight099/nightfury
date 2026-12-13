"use client";

import { useEffect, useRef } from "react";
import * as THREE from "three";

interface Palette {
  bg: number;
  fog: number;
  ambient: number;
  grid: [number, number];
  floor: number;
  wall: number;
  edge: number;
  box: number;
  pole: number;
  link: number;
  figure: number;
  gold: number;
  mint: number;
  stars: boolean;
  additive: boolean;
}

const PALETTES: Record<"dark" | "light", Palette> = {
  dark: {
    bg: 0x0a0a0a,
    fog: 0x0a0a0a,
    ambient: 0.55,
    grid: [0x222222, 0x161616],
    floor: 0x101010,
    wall: 0x161616,
    edge: 0x3a3a3a,
    box: 0x161616,
    pole: 0x2e2e2e,
    link: 0x3a3a3a,
    figure: 0x050505,
    gold: 0xffca64,
    mint: 0x64e6c2,
    stars: true,
    additive: true,
  },
  light: {
    bg: 0xffffff,
    fog: 0xffffff,
    ambient: 2.6,
    grid: [0xdedede, 0xededed],
    floor: 0xf6f6f6,
    wall: 0xf0f0f0,
    edge: 0xbdbdbd,
    box: 0x1a1a1a,
    pole: 0xc4c4c4,
    link: 0xc8c8c8,
    figure: 0x1a1a1a,
    gold: 0xe09a12,
    mint: 0x10a37f,
    stars: false,
    additive: false,
  },
};

interface Shot {
  at: number;
  pos: [number, number, number];
  look: [number, number, number];
}

const SHOTS: Shot[] = [
  { at: 0.0, pos: [21, 13, 25], look: [-1, 0, 0] },
  { at: 0.18, pos: [0.01, 34, 0.5], look: [0, 0, 0] },
  { at: 0.42, pos: [5, 4.2, 7], look: [0, 1.4, 0] },
  { at: 0.62, pos: [-4, 14, 13], look: [0, 6, 0] },
  { at: 0.8, pos: [-22, 11, -14], look: [0, 0, 0] },
  { at: 1.0, pos: [26, 30, 30], look: [0, 0, 0] },
];

const CAMERAS: { pos: [number, number, number]; yaw: number; sweep: number }[] = [
  { pos: [-9, 3, -7], yaw: Math.PI * 0.25, sweep: 0.5 },
  { pos: [9, 3, -7], yaw: Math.PI * 0.75, sweep: 0.45 },
  { pos: [-9, 3, 7], yaw: -Math.PI * 0.25, sweep: 0.55 },
  { pos: [9, 3, 7], yaw: -Math.PI * 0.75, sweep: 0.4 },
  { pos: [0, 3, -9], yaw: Math.PI * 0.5, sweep: 0.6 },
  { pos: [0, 3, 9], yaw: -Math.PI * 0.5, sweep: 0.6 },
  { pos: [-12, 3, 0], yaw: 0, sweep: 0.5 },
  { pos: [12, 3, 0], yaw: Math.PI, sweep: 0.5 },
];

const WALLS: [number, number, number, number][] = [
  [-13, -10, 13, -10],
  [13, -10, 13, 10],
  [13, 10, -13, 10],
  [-13, 10, -13, -10],
  [-13, -3, -4, -3],
  [4, -3, 13, -3],
  [-13, 3, -6, 3],
  [6, 3, 13, 3],
  [-4, -10, -4, -6],
  [4, 6, 4, 10],
];

const PATH: [number, number][] = [
  [-11, 8],
  [-2, 6],
  [2, 0],
  [-1, -5],
  [8, -8],
  [11, -1],
  [6, 5],
  [-11, 8],
];

function smooth(t: number) {
  return t * t * (3 - 2 * t);
}

function shotAt(p: number, out: { pos: THREE.Vector3; look: THREE.Vector3 }) {
  let i = 0;
  while (i < SHOTS.length - 2 && p > SHOTS[i + 1].at) i++;
  const a = SHOTS[i];
  const b = SHOTS[i + 1];
  const t = smooth(THREE.MathUtils.clamp((p - a.at) / (b.at - a.at), 0, 1));
  out.pos.set(...a.pos).lerp(new THREE.Vector3(...b.pos), t);
  out.look.set(...a.look).lerp(new THREE.Vector3(...b.look), t);
}

function pathPoint(u: number, out: THREE.Vector3) {
  const segs = PATH.length - 1;
  const f = (u % 1) * segs;
  const i = Math.floor(f);
  const t = f - i;
  const [ax, az] = PATH[i];
  const [bx, bz] = PATH[i + 1];
  return out.set(ax + (bx - ax) * t, 0, az + (bz - az) * t);
}

export default function NightScene() {
  const host = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "high-performance" });
    } catch {
      return;
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    const land = el.closest<HTMLElement>(".nw-land");
    let pal = PALETTES[land?.dataset.theme === "light" ? "light" : "dark"];
    renderer.setClearColor(pal.bg, 1);
    el.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    const fog = new THREE.FogExp2(pal.fog, 0.022);
    scene.fog = fog;
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 400);

    const ambient = new THREE.AmbientLight(0xffffff, pal.ambient);
    scene.add(ambient);
    const moon = new THREE.DirectionalLight(0xdfe6ff, 0.5);
    moon.position.set(-20, 30, 10);
    scene.add(moon);

    let grid = new THREE.GridHelper(60, 60, pal.grid[0], pal.grid[1]);
    scene.add(grid);
    const floorMat = new THREE.MeshStandardMaterial({ color: pal.floor, roughness: 1 });
    const floor = new THREE.Mesh(
      new THREE.PlaneGeometry(26, 20),
      floorMat,
    );
    floor.rotation.x = -Math.PI / 2;
    floor.position.y = 0.01;
    scene.add(floor);

    const wallMat = new THREE.MeshStandardMaterial({ color: pal.wall, roughness: 0.9, transparent: true, opacity: 0.9 });
    const edgeMat = new THREE.LineBasicMaterial({ color: pal.edge });
    const boxMat = new THREE.MeshStandardMaterial({ color: pal.box, metalness: 0.6, roughness: 0.35 });
    const poleMat = new THREE.MeshStandardMaterial({ color: pal.pole });
    const linkMat = new THREE.LineDashedMaterial({ color: pal.link, dashSize: 0.3, gapSize: 0.2 });
    const dotMat = new THREE.MeshBasicMaterial({ color: pal.mint });
    for (const [x1, z1, x2, z2] of WALLS) {
      const len = Math.hypot(x2 - x1, z2 - z1);
      const g = new THREE.BoxGeometry(len, 2.4, 0.18);
      const m = new THREE.Mesh(g, wallMat);
      m.position.set((x1 + x2) / 2, 1.2, (z1 + z2) / 2);
      m.rotation.y = -Math.atan2(z2 - z1, x2 - x1);
      scene.add(m);
      const e = new THREE.LineSegments(new THREE.EdgesGeometry(g), edgeMat);
      e.position.copy(m.position);
      e.rotation.copy(m.rotation);
      scene.add(e);
    }

    const box = new THREE.Group();
    const boxGeo = new THREE.BoxGeometry(1.6, 0.6, 1.1);
    box.add(new THREE.Mesh(boxGeo, boxMat));
    const boxEdge = new THREE.LineSegments(new THREE.EdgesGeometry(boxGeo), new THREE.LineBasicMaterial({ color: pal.mint }));
    box.add(boxEdge);
    const led = new THREE.Mesh(new THREE.SphereGeometry(0.06, 12, 12), new THREE.MeshBasicMaterial({ color: pal.mint }));
    led.position.set(0.6, 0.05, 0.56);
    box.add(led);
    const halo = new THREE.Mesh(
      new THREE.RingGeometry(1.2, 1.35, 64),
      new THREE.MeshBasicMaterial({ color: pal.mint, transparent: true, opacity: 0.4, side: THREE.DoubleSide, depthWrite: false }),
    );
    halo.rotation.x = -Math.PI / 2;
    halo.position.y = -0.28;
    box.add(halo);
    box.position.set(0, 0.32, 0);
    scene.add(box);
    const boxLight = new THREE.PointLight(pal.mint, 6, 9, 2);
    boxLight.position.set(0, 1.4, 0);
    scene.add(boxLight);

    const cloud = new THREE.Group();
    const ringMat = new THREE.MeshBasicMaterial({ color: pal.gold, transparent: true, opacity: 0.55, depthWrite: false, side: THREE.DoubleSide });
    const rings = [2.2, 1.6, 1.0].map((r, i) => {
      const ring = new THREE.Mesh(new THREE.TorusGeometry(r, 0.025, 8, 96), ringMat);
      ring.rotation.x = Math.PI / 2 + i * 0.4;
      cloud.add(ring);
      return ring;
    });
    cloud.position.set(0, 11, 0);
    scene.add(cloud);

    interface Cam {
      head: THREE.Group;
      cone: THREE.Mesh;
      mat: THREE.MeshBasicMaterial;
      yaw: number;
      sweep: number;
      phase: number;
      link: THREE.Line;
      dots: THREE.Mesh[];
    }
    const cams: Cam[] = [];
    const coneLen = 7.5;
    const coneGeo = new THREE.ConeGeometry(2.6, coneLen, 32, 1, true);
    coneGeo.translate(0, -coneLen / 2, 0);
    coneGeo.rotateZ(Math.PI / 2);
    const dotGeo = new THREE.SphereGeometry(0.07, 8, 8);
    CAMERAS.forEach((c, i) => {
      const pole = new THREE.Mesh(new THREE.CylinderGeometry(0.05, 0.05, c.pos[1]), poleMat);
      pole.position.set(c.pos[0], c.pos[1] / 2, c.pos[2]);
      scene.add(pole);
      const head = new THREE.Group();
      head.position.set(...c.pos);
      const body = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.3, 0.3), new THREE.MeshStandardMaterial({ color: 0x9aa6b4, metalness: 0.5, roughness: 0.4 }));
      body.position.x = 0.2;
      head.add(body);
      const mat = new THREE.MeshBasicMaterial({ color: pal.mint, transparent: true, opacity: 0.07, depthWrite: false, side: THREE.DoubleSide });
      const cone = new THREE.Mesh(coneGeo, mat);
      cone.rotation.z = -0.32;
      head.add(cone);
      scene.add(head);

      const curve = new THREE.QuadraticBezierCurve3(
        new THREE.Vector3(c.pos[0], 0.05, c.pos[2]),
        new THREE.Vector3(c.pos[0] / 2, 0.05, c.pos[2] / 2),
        new THREE.Vector3(0, 0.05, 0),
      );
      const link = new THREE.Line(
        new THREE.BufferGeometry().setFromPoints(curve.getPoints(24)),
        linkMat,
      );
      link.computeLineDistances();
      link.userData.curve = curve;
      scene.add(link);
      const dots = Array.from({ length: 3 }, () => {
        const d = new THREE.Mesh(dotGeo, dotMat);
        scene.add(d);
        return d;
      });
      cams.push({ head, cone, mat, yaw: c.yaw, sweep: c.sweep, phase: i * 1.3, link, dots });
    });

    const walker = new THREE.Group();
    const figMat = new THREE.MeshStandardMaterial({ color: pal.figure, roughness: 1 });
    const torso = new THREE.Mesh(new THREE.CapsuleGeometry(0.26, 0.8, 4, 12), figMat);
    torso.position.y = 0.95;
    walker.add(torso);
    const headM = new THREE.Mesh(new THREE.SphereGeometry(0.2, 16, 16), figMat);
    headM.position.y = 1.75;
    walker.add(headM);
    const tagGeo = new THREE.BoxGeometry(0.9, 2.2, 0.9);
    const tag = new THREE.LineSegments(new THREE.EdgesGeometry(tagGeo), new THREE.LineBasicMaterial({ color: pal.gold, transparent: true }));
    tag.position.y = 1.05;
    walker.add(tag);
    scene.add(walker);

    const packets: { mesh: THREE.Mesh; t: number }[] = [];
    const packetGeo = new THREE.OctahedronGeometry(0.22);
    const packetMat = new THREE.MeshBasicMaterial({ color: pal.gold });
    let lastPacket = 0;

    const starCount = 700;
    const starPos = new Float32Array(starCount * 3);
    for (let i = 0; i < starCount; i++) {
      const r = 60 + Math.random() * 80;
      const th = Math.random() * Math.PI * 2;
      const ph = Math.random() * Math.PI * 0.45;
      starPos[i * 3] = r * Math.sin(ph) * Math.cos(th);
      starPos[i * 3 + 1] = r * Math.cos(ph) + 5;
      starPos[i * 3 + 2] = r * Math.sin(ph) * Math.sin(th);
    }
    const starGeo = new THREE.BufferGeometry();
    starGeo.setAttribute("position", new THREE.BufferAttribute(starPos, 3));
    const stars = new THREE.Points(starGeo, new THREE.PointsMaterial({ color: 0x8a8a8a, size: 0.35, sizeAttenuation: true, fog: false }));
    scene.add(stars);

    const blend = () => (pal.additive ? THREE.AdditiveBlending : THREE.NormalBlending);
    const applyPalette = () => {
      renderer.setClearColor(pal.bg, 1);
      fog.color.setHex(pal.fog);
      ambient.intensity = pal.ambient;
      scene.remove(grid);
      grid.geometry.dispose();
      (grid.material as THREE.Material).dispose();
      grid = new THREE.GridHelper(60, 60, pal.grid[0], pal.grid[1]);
      scene.add(grid);
      floorMat.color.setHex(pal.floor);
      wallMat.color.setHex(pal.wall);
      edgeMat.color.setHex(pal.edge);
      boxMat.color.setHex(pal.box);
      poleMat.color.setHex(pal.pole);
      linkMat.color.setHex(pal.link);
      dotMat.color.setHex(pal.mint);
      figMat.color.setHex(pal.figure);
      (boxEdge.material as THREE.LineBasicMaterial).color.setHex(pal.mint);
      const haloMat = halo.material as THREE.MeshBasicMaterial;
      haloMat.color.setHex(pal.mint);
      haloMat.blending = blend();
      haloMat.needsUpdate = true;
      boxLight.color.setHex(pal.mint);
      ringMat.color.setHex(pal.gold);
      ringMat.blending = blend();
      ringMat.needsUpdate = true;
      (tag.material as THREE.LineBasicMaterial).color.setHex(pal.gold);
      packetMat.color.setHex(pal.gold);
      for (const c of cams) {
        c.mat.blending = blend();
        c.mat.needsUpdate = true;
      }
      stars.visible = pal.stars;
    };
    applyPalette();
    const themeWatch = new MutationObserver(() => {
      const next = PALETTES[land?.dataset.theme === "light" ? "light" : "dark"];
      if (next === pal) return;
      pal = next;
      applyPalette();
      if (still) frame();
    });
    if (land) themeWatch.observe(land, { attributes: true, attributeFilter: ["data-theme"] });

    const resize = () => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      camera.fov = w < 700 ? 58 : 42;
      if (w >= 1024) camera.setViewOffset(w, h, -w * 0.17, 0, w, h);
      else camera.clearViewOffset();
      camera.updateProjectionMatrix();
    };
    resize();
    window.addEventListener("resize", resize);

    let target = 0;
    let progress = 0;
    const onScroll = () => {
      const max = document.documentElement.scrollHeight - window.innerHeight;
      target = max > 0 ? window.scrollY / max : 0;
    };
    onScroll();
    progress = target;
    window.addEventListener("scroll", onScroll, { passive: true });

    const mouse = new THREE.Vector2();
    const onMove = (e: PointerEvent) => {
      mouse.set(e.clientX / window.innerWidth - 0.5, e.clientY / window.innerHeight - 0.5);
    };
    window.addEventListener("pointermove", onMove);

    const shot = { pos: new THREE.Vector3(), look: new THREE.Vector3() };
    const walkerPos = new THREE.Vector3();
    const toWalker = new THREE.Vector3();
    const fwd = new THREE.Vector3();
    const timer = new THREE.Timer();
    let raf = 0;
    let visible = true;

    const frame = () => {
      timer.update();
      const t = still ? 4 : timer.getElapsed();
      progress += (target - progress) * (still ? 1 : 0.06);

      shotAt(progress, shot);
      camera.position.copy(shot.pos);
      camera.position.x += mouse.x * 1.6;
      camera.position.y -= mouse.y * 1.0;
      camera.lookAt(shot.look);

      pathPoint(t * 0.018, walkerPos);
      const ahead = pathPoint(t * 0.018 + 0.002, new THREE.Vector3());
      walker.position.copy(walkerPos);
      walker.lookAt(ahead.x, 0, ahead.z);
      walker.position.y = Math.abs(Math.sin(t * 6)) * 0.05;

      let seen = false;
      for (const c of cams) {
        const yaw = c.yaw + Math.sin(t * 0.35 + c.phase) * c.sweep;
        c.head.rotation.y = yaw;
        fwd.set(Math.cos(yaw), 0, -Math.sin(yaw));
        toWalker.copy(walkerPos).sub(c.head.position).setY(0);
        const d = toWalker.length();
        const hit = d < coneLen && fwd.dot(toWalker.normalize()) > Math.cos(0.36);
        if (hit) seen = true;
        c.mat.color.setHex(hit ? pal.gold : pal.mint);
        c.mat.opacity += ((hit ? 0.24 : 0.09) - c.mat.opacity) * 0.15;
        const curve = c.link.userData.curve as THREE.QuadraticBezierCurve3;
        c.dots.forEach((dot, k) => {
          dot.position.copy(curve.getPoint((t * 0.4 + k / 3 + c.phase) % 1));
        });
      }
      (tag.material as THREE.LineBasicMaterial).opacity = seen ? 0.5 + Math.sin(t * 10) * 0.4 : 0;

      if (seen && t - lastPacket > 2.4) {
        lastPacket = t;
        const m = new THREE.Mesh(packetGeo, packetMat);
        scene.add(m);
        packets.push({ mesh: m, t: 0 });
      }
      for (let i = packets.length - 1; i >= 0; i--) {
        const p = packets[i];
        p.t += 0.008;
        const e = smooth(Math.min(p.t, 1));
        p.mesh.position.set(Math.sin(p.t * 8) * 0.3 * (1 - e), 0.6 + e * 10.4, Math.cos(p.t * 8) * 0.3 * (1 - e));
        p.mesh.rotation.y += 0.08;
        p.mesh.scale.setScalar(1 - e * 0.6);
        if (p.t >= 1) {
          scene.remove(p.mesh);
          packets.splice(i, 1);
        }
      }

      rings.forEach((r, i) => (r.rotation.z = t * (0.2 + i * 0.15)));
      const sky = THREE.MathUtils.smoothstep(progress, 0.3, 0.42) * (1 - THREE.MathUtils.smoothstep(progress, 0.7, 0.8));
      ringMat.opacity = (0.3 + 0.25 * (0.5 + 0.5 * Math.sin(t * 2))) * (0.12 + 0.88 * sky);
      cloud.visible = ringMat.opacity > 0.01;
      const pulse = 0.5 + 0.5 * Math.sin(t * 2.4);
      (halo.material as THREE.MeshBasicMaterial).opacity = 0.15 + pulse * 0.35;
      halo.scale.setScalar(1 + pulse * 0.25);
      boxLight.intensity = 4 + pulse * 3;
      (led.material as THREE.MeshBasicMaterial).color.setHex(seen ? pal.gold : pal.mint);

      renderer.render(scene, camera);
      if (!still && visible) raf = requestAnimationFrame(frame);
    };

    const onVis = () => {
      visible = document.visibilityState === "visible";
      if (visible && !still) {
        cancelAnimationFrame(raf);
        raf = requestAnimationFrame(frame);
      }
    };
    document.addEventListener("visibilitychange", onVis);
    if (still) {
      window.addEventListener("scroll", frame, { passive: true });
      frame();
    } else {
      raf = requestAnimationFrame(frame);
    }

    return () => {
      cancelAnimationFrame(raf);
      themeWatch.disconnect();
      window.removeEventListener("resize", resize);
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("scroll", frame);
      window.removeEventListener("pointermove", onMove);
      document.removeEventListener("visibilitychange", onVis);
      scene.traverse((o) => {
        const m = o as THREE.Mesh;
        m.geometry?.dispose();
        const mat = m.material as THREE.Material | THREE.Material[] | undefined;
        if (Array.isArray(mat)) mat.forEach((x) => x.dispose());
        else mat?.dispose();
      });
      renderer.dispose();
      renderer.domElement.remove();
    };
  }, []);

  return <div ref={host} aria-hidden className="pointer-events-none fixed inset-0 -z-0 [&>canvas]:block [&>canvas]:h-full [&>canvas]:w-full" />;
}
