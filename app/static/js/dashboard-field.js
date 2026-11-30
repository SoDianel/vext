import * as THREE from '../vendor/three/three.module.min.js';

// A format's share is represented by the length of its arc. Exact values remain
// available in the graph legend and its format details dialog.
export function mountField(host, formats) {
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true, powerPreference: 'low-power' });
  } catch (_) { /* Keep the dashboard usable when WebGL is unavailable. */ return null; }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
  renderer.setClearColor(0x000000, 0);
  host.appendChild(renderer.domElement);
  const visual = host.closest('.dash-field-visual');
  visual.classList.add('is-live');

  const scene = new THREE.Scene();
  const camera = new THREE.OrthographicCamera(-2, 2, 2, -2, 0.1, 50);
  camera.position.set(0, 0, 12);
  const group = new THREE.Group();
  scene.add(group);
  group.rotation.set(0.45, -0.25, -0.2);
  const values = formats.filter(x => x.count > 0).slice(0, 6);
  const total = formats.reduce((n, x) => n + (Number(x.count) || 0), 0) || 1;
  const materials = [];
  const geometries = [];
  const neutral = new THREE.MeshBasicMaterial({ color: 0x8f8b82, transparent: true, opacity: 0.35 });
  materials.push(neutral);
  // Concentric paths encode the same ordered formats as the legend.
  values.forEach((item, i) => {
    const accent = new THREE.MeshBasicMaterial({ color: item.color || 0xe65a39 });
    materials.push(accent);
    const radius = 1.05 + i * 0.16;
    const track = new THREE.TorusGeometry(radius, 0.008, 5, 128);
    const segment = new THREE.TorusGeometry(radius, 0.025, 6, 100, Math.max(0.01, (Number(item.count) / total) * Math.PI * 2));
    geometries.push(track, segment);
    const arc = new THREE.Mesh(segment, accent);
    arc.rotation.z = Math.PI / 2;
    group.add(new THREE.Mesh(track, neutral), arc);
  });
  const core = new THREE.IcosahedronGeometry(0.55, 1);
  const edges = new THREE.EdgesGeometry(core);
  geometries.push(core, edges);
  const lineMaterial = new THREE.LineBasicMaterial({ color: 0xe65a39 });
  materials.push(lineMaterial);
  group.add(new THREE.LineSegments(edges, lineMaterial));

  let frame = 0;
  let stopped = false;
  let last = 0;
  const resize = () => {
    const w = host.clientWidth, h = host.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h, false);
    const aspect = w / h;
    camera.left = -2.25 * aspect; camera.right = 2.25 * aspect;
    camera.top = 2.25; camera.bottom = -2.25;
    camera.updateProjectionMatrix();
    renderer.render(scene, camera);
  };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(resize) : null;
  if (observer) observer.observe(host);
  else window.addEventListener('resize', resize);
  function tick(now) {
    if (stopped) return;
    if (!document.hidden) {
      const delta = last ? Math.min(now - last, 50) : 0;
      group.rotation.y += delta * 0.00009;
      group.rotation.z += delta * 0.000025;
      renderer.render(scene, camera);
    }
    last = now;
    frame = requestAnimationFrame(tick);
  }
  const lost = event => { event.preventDefault(); visual.classList.remove('is-live'); };
  renderer.domElement.addEventListener('webglcontextlost', lost);
  resize();
  frame = requestAnimationFrame(tick);
  return () => {
    stopped = true;
    cancelAnimationFrame(frame);
    if (observer) observer.disconnect();
    else window.removeEventListener('resize', resize);
    renderer.domElement.removeEventListener('webglcontextlost', lost);
    geometries.forEach(x => x.dispose());
    materials.forEach(x => x.dispose());
    renderer.dispose();
    renderer.domElement.remove();
    visual.classList.remove('is-live');
  };
}
