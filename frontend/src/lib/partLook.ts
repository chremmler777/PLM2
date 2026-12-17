/**
 * How a part looks in the viewer: calm grey with light that stays with the eye
 * (every side reads equally well), dark part edges, and a filled section when
 * the cut plane is on. Same look as the Fill Viewer.
 */
import { BufferAttribute, BufferGeometry, Color, DoubleSide, LineSegments, Mesh, ShaderMaterial, Vector2 } from 'three'
import type { Material, MeshStandardMaterial, Object3D, WebGLRenderer } from 'three'
import { creaseMesh } from './creaseMesh'

export const EDGES_NAME = 'part-edges'
/** Grey our converter writes into every glb: shown in the viewer's own grey. Any other colour is kept. */
const CONVERTER_GREY: [number, number, number] = [0.7, 0.7, 0.75]
const PART_GREY: [number, number, number] = [0.815, 0.83, 0.845]

const PART_VERT = /* glsl */ `
#include <common>
#include <logdepthbuf_pars_vertex>
#include <clipping_planes_pars_vertex>
varying vec3 vN;
void main() {
  vN = normalMatrix * normal;
  vec4 mvPosition = modelViewMatrix * vec4(position, 1.);
  gl_Position = projectionMatrix * mvPosition;
  #include <logdepthbuf_vertex>
  #include <clipping_planes_vertex>
}`

const PART_FRAG = /* glsl */ `
#include <common>
#include <logdepthbuf_pars_fragment>
#include <clipping_planes_pars_fragment>
uniform vec3 uColor, uSection;
varying vec3 vN;
void main() {
  #include <clipping_planes_fragment>
  #include <logdepthbuf_fragment>
  vec3 n = normalize(vN);
  if (!gl_FrontFacing) n = -n;
  float light = .7 + .27 * max(dot(n, vec3(-.32, .52, .79)), 0.) + .1 * max(dot(n, vec3(.55, -.2, .81)), 0.);
  vec3 col = uColor * light;
  #if NUM_CLIPPING_PLANES > 0
  // A wall seen from inside: the eye looks into the cut, so this is the cut face.
  if (!gl_FrontFacing) col = uSection;
  #endif
  gl_FragColor = vec4(col, 1.);
}`

// An edge lies in the surface: it is pulled towards the eye by 1.5 pixels, so
// the surface does not swallow half of it, while walls in front still hide it.
const EDGE_VERT = /* glsl */ `
#include <common>
#include <logdepthbuf_pars_vertex>
#include <clipping_planes_pars_vertex>
uniform float uViewH;
void main() {
  vec4 mvPosition = modelViewMatrix * vec4(position, 1.);
  #include <clipping_planes_vertex>
  float px = 2. / (projectionMatrix[1][1] * uViewH);
  if (isPerspectiveMatrix(projectionMatrix)) mvPosition.xyz *= 1. - min(1.5 * px, .5);
  else mvPosition.z += 1.5 * px;
  gl_Position = projectionMatrix * mvPosition;
  #include <logdepthbuf_vertex>
}`

const EDGE_FRAG = /* glsl */ `
#include <common>
#include <logdepthbuf_pars_fragment>
#include <clipping_planes_pars_fragment>
uniform vec3 uColor;
uniform float uAlpha;
void main() {
  #include <clipping_planes_fragment>
  #include <logdepthbuf_fragment>
  gl_FragColor = vec4(uColor, uAlpha);
}`

const rgb = (c: [number, number, number]) => new Color().setRGB(c[0], c[1], c[2])

function partColor(material: Material): Color {
  const c = (material as MeshStandardMaterial).color
  if (!c) return rgb(PART_GREY)
  const grey = [c.r, c.g, c.b].every((x, i) => Math.abs(x - CONVERTER_GREY[i]) < 0.01)
  return grey ? rgb(PART_GREY) : c.clone().convertLinearToSRGB()
}

function partMaterial(color: Color): ShaderMaterial {
  return new ShaderMaterial({
    vertexShader: PART_VERT, fragmentShader: PART_FRAG, side: DoubleSide, clipping: true,
    uniforms: { uColor: { value: color }, uSection: { value: new Color().setRGB(0.93, 0.56, 0.27) } },
  })
}

function edgeLines(points: Float32Array): LineSegments {
  const geometry = new BufferGeometry()
  geometry.setAttribute('position', new BufferAttribute(points, 3))
  const material = new ShaderMaterial({
    vertexShader: EDGE_VERT, fragmentShader: EDGE_FRAG, transparent: true, depthWrite: false, clipping: true,
    uniforms: { uColor: { value: new Color().setRGB(0.16, 0.21, 0.26) }, uAlpha: { value: 0.55 }, uViewH: { value: 800 } },
  })
  const lines = new LineSegments(geometry, material)
  lines.name = EDGES_NAME
  lines.renderOrder = 1
  lines.raycast = () => {} // clicks (pivot, measuring) belong to the surface
  const buffer = new Vector2()
  lines.onBeforeRender = (renderer: WebGLRenderer) => {
    material.uniforms.uViewH.value = renderer.getDrawingBufferSize(buffer).y
    material.uniformsNeedUpdate = true
  }
  return lines
}

/** Gives every mesh of a loaded model the part look. Textured or vertex-coloured meshes keep their own material. */
export function applyPartLook(root: Object3D): void {
  const meshes: Mesh[] = []
  root.traverse((o) => { if ((o as Mesh).isMesh) meshes.push(o as Mesh) })
  for (const mesh of meshes) {
    const { position, color } = mesh.geometry.attributes
    const index = mesh.geometry.index
    if (!position || !index || !(position.array instanceof Float32Array) || (position as { isInterleavedBufferAttribute?: boolean }).isInterleavedBufferAttribute) continue
    const { edges, normals } = creaseMesh(position.array, index.array as Uint32Array)
    mesh.geometry.setAttribute('normal', new BufferAttribute(normals, 3))
    if (edges.length) mesh.add(edgeLines(edges))
    const old = mesh.material
    if (Array.isArray(old) || (old as MeshStandardMaterial).map || color) continue
    mesh.material = partMaterial(partColor(old))
    old.dispose()
  }
}

export function setEdgesVisible(root: Object3D, visible: boolean): void {
  root.traverse((o) => { if (o.name === EDGES_NAME) o.visible = visible })
}
