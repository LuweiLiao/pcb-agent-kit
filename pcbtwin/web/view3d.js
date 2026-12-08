// 3D 视图：板（按板框挤出 1.6 mm）+ AD 内嵌 STEP 转出的器件网格；器件按方案位姿整体移动
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

function colorFor(ref, c) {
  if (c.fixed) return 0xe8e2d0;
  const p = ref.replace(/\d+$/, '');
  return { U: 0x202226, C: 0xc8a46a, R: 0x2a2a2a, D: 0x3a3d44, L: 0x5a5a5a, X: 0xb8bcc4, T: 0x303030, LED: 0xeeeeee }[p] ?? 0x707070;
}

export async function init(el, board) {
  const W = el.clientWidth, H = el.clientHeight;
  const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
  renderer.setPixelRatio(window.devicePixelRatio); renderer.setSize(W, H); el.appendChild(renderer.domElement);
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0x1b1d22);
  const cam = new THREE.PerspectiveCamera(35, W / H, 0.5, 2000); cam.up.set(0, 0, 1); cam.position.set(0, -110, 90);
  const ctl = new OrbitControls(cam, renderer.domElement); ctl.target.set(0, 0, -0.8); ctl.update();
  scene.add(new THREE.HemisphereLight(0xffffff, 0x334455, 1.6));
  const dl = new THREE.DirectionalLight(0xffffff, 1.6); dl.position.set(40, -60, 120); scene.add(dl);
  const dl2 = new THREE.DirectionalLight(0xffffff, 0.8); dl2.position.set(-40, 60, -120); scene.add(dl2);

  // 板
  const sh = new THREE.Shape(board.outline.map(([x, y]) => new THREE.Vector2(x, y)));
  const g = new THREE.ExtrudeGeometry(sh, { depth: 1.6, bevelEnabled: false });
  const brd = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ color: 0x1d5c34, roughness: 0.8 }));
  brd.position.z = -1.6; scene.add(brd);

  // 网格
  const idx = await (await fetch('data/bodies.json')).json();
  const geos = {};
  const need = [...new Set(idx.bodies.map((b) => b.model))];
  await Promise.all(need.map(async (k) => {
    const buf = await (await fetch(`data/mesh/${k}.bin`)).arrayBuffer();
    const [nv, ni] = new Uint32Array(buf, 0, 2);
    const v = new Float32Array(buf, 8, nv * 3), i = new Uint32Array(buf, 8 + nv * 12, ni);
    const geo = new THREE.BufferGeometry(); geo.setAttribute('position', new THREE.BufferAttribute(v, 3)); geo.setIndex(new THREE.BufferAttribute(i, 1));
    geo.computeVertexNormals(); geos[k] = geo;
  }));
  const groups = {};
  for (const ref in board.comps) {
    const grp = new THREE.Group(); grp.userData.ref = ref; groups[ref] = grp; scene.add(grp);
  }
  // 换面：在器件组局部系里左乘 diag(-1,1,-1) 并绕板中面（z=-0.8）翻转 = 绕世界 y 轴转 180°，行列式 +1，不会变成镜像体；组本身的位姿 vrot 已取反
  const FLIP = new THREE.Matrix4().set(-1, 0, 0, 0, 0, 1, 0, 0, 0, 0, -1, -1.6, 0, 0, 0, 1);
  const mats = {};
  for (const b of idx.bodies) {
    const c = board.comps[b.ref]; const col = colorFor(b.ref, c);
    mats[col] ||= new THREE.MeshStandardMaterial({ color: col, roughness: 0.55, metalness: 0.15 });
    const mesh = new THREE.Mesh(geos[b.model], mats[col]);
    mesh.matrixAutoUpdate = false; mesh.userData.m0 = new THREE.Matrix4().fromArray(b.m); mesh.matrix.copy(mesh.userData.m0);
    (groups[b.ref].userData.meshes ||= []).push(mesh);
    groups[b.ref].add(mesh);
  }
  function update(pl) {
    for (const ref in groups) {
      const c = board.comps[ref]; const o = pl[ref];
      const x = o ? o.x : c.x, y = o ? o.y : c.y, v = o ? o.vrot : c.vrot;
      groups[ref].position.set(x, y, 0); groups[ref].rotation.set(0, 0, v * Math.PI / 180);
      const fl = !!(o && o.flip);
      if (groups[ref].userData.fl !== fl) {
        groups[ref].userData.fl = fl;
        for (const m of groups[ref].userData.meshes || []) { m.matrix.copy(fl ? FLIP.clone().multiply(m.userData.m0) : m.userData.m0); m.matrixWorldNeedsUpdate = true; }
      }
    }
  }
  function loop() { requestAnimationFrame(loop); renderer.render(scene, cam); }
  loop();
  window.addEventListener('resize', () => { const w = el.clientWidth, h = el.clientHeight; if (!w) return; renderer.setSize(w, h); cam.aspect = w / h; cam.updateProjectionMatrix(); });
  return { update, cam, ctl, scene };
}
