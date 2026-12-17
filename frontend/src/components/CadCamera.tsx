import { useEffect, useImperativeHandle, useRef, forwardRef } from 'react'
import * as THREE from 'three'
import { useFrame, useThree } from '@react-three/fiber'
import { GizmoHelper, GizmoViewcube } from '@react-three/drei'
import { CUBE_FACES, CUBE_TURN, fitExtent, viewQuat } from '../lib/cadViews'

export type Projection = 'ortho' | 'persp'

/** Perspective lens: a normal lens, not the wide 50 deg that made parts look distorted. */
export const PERSP_FOV = 30

interface ControlsLike {
  target: THREE.Vector3
  object: THREE.Camera
  update: () => unknown
  enableDamping?: boolean
}

export interface CadCameraHandle {
  /** Snap to a view direction (camera at target + dir), upright, animated. */
  snapTo: (dir: THREE.Vector3) => void
  /** Show the whole part: from `from` (seen from its middle, upright), or from where the eye is now. */
  fit: (box: { center: [number, number, number]; size: [number, number, number] }, from?: THREE.Vector3, animate?: boolean) => void
}

interface Pose { q: THREE.Quaternion; target: THREE.Vector3; dist: number; zoom: number }

interface CadCameraProps {
  projection: Projection
  controlsRef: React.MutableRefObject<ControlsLike | null>
  /** Largest model dimension: sets the parallel camera's clip range. */
  modelSize: number
  /** View cube in the corner (off while snapshots must stay clean is not needed: it is a separate HUD scene). */
  showCube?: boolean
}

function pose(controls: ControlsLike): Pose {
  const cam = controls.object as THREE.PerspectiveCamera
  return {
    q: cam.quaternion.clone(), target: controls.target.clone(),
    dist: Math.max(cam.position.distanceTo(controls.target), 1e-6), zoom: cam.zoom,
  }
}

function place(controls: ControlsLike, p: Pose) {
  const cam = controls.object as THREE.PerspectiveCamera
  controls.target.copy(p.target)
  cam.position.copy(p.target).add(new THREE.Vector3(0, 0, p.dist).applyQuaternion(p.q))
  cam.up.set(0, 1, 0).applyQuaternion(p.q)
  cam.quaternion.copy(p.q)
  cam.zoom = p.zoom
  cam.updateProjectionMatrix()
  controls.update()
}

/**
 * CAD camera: parallel (orthographic) projection by default, perspective on
 * request, switched without a jump (same pose, same apparent size), plus a
 * view cube that snaps to faces / edges / corners. drei's own cube animation
 * is not used: it resets the camera's up vector and assumes the world origin,
 * which fights the free trackball rotation.
 */
export const CadCamera = forwardRef<CadCameraHandle, CadCameraProps>(function CadCamera(
  { projection, controlsRef, modelSize, showCube = true }, ref,
) {
  const set = useThree((s) => s.set)
  const size = useThree((s) => s.size)
  const camera = useThree((s) => s.camera)
  const pendingTarget = useRef<THREE.Vector3 | null>(null)
  const anim = useRef<{ from: Pose; to: Pose; t: number } | null>(null)

  const moveTo = (controls: ControlsLike, to: Pose, animate: boolean) => {
    // Leftover damped pan / rotate must not push the new view away.
    const damping = controls.enableDamping
    controls.enableDamping = false
    controls.update()
    controls.enableDamping = damping
    if (animate && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      anim.current = { from: pose(controls), to, t: 0 }
    } else {
      anim.current = null
      place(controls, to)
    }
  }

  // Switch projection, keeping pose and apparent size.
  useEffect(() => {
    const isOrtho = (camera as THREE.OrthographicCamera).isOrthographicCamera === true
    if ((projection === 'ortho') === isOrtho) return
    const controls = controlsRef.current
    const target = controls ? controls.target.clone() : new THREE.Vector3()
    const dist = Math.max(camera.position.distanceTo(target), 1e-6)
    const viewDir = target.clone().sub(camera.position).normalize()
    let next: THREE.Camera
    if (projection === 'ortho') {
      const p = camera as THREE.PerspectiveCamera
      const visibleH = 2 * dist * Math.tan((p.fov * Math.PI) / 360)
      const o = new THREE.OrthographicCamera(-size.width / 2, size.width / 2, size.height / 2, -size.height / 2,
        -modelSize * 50, modelSize * 50 + dist * 10)
      o.zoom = size.height / Math.max(visibleH, 1e-9)
      o.position.copy(camera.position)
      next = o
    } else {
      const o = camera as THREE.OrthographicCamera
      const visibleH = (o.top - o.bottom) / o.zoom
      const d = visibleH / (2 * Math.tan((PERSP_FOV * Math.PI) / 360))
      const p = new THREE.PerspectiveCamera(PERSP_FOV, size.width / Math.max(size.height, 1),
        Math.max(d / 1000, 1e-5), d * 20 + modelSize * 10)
      p.position.copy(target).sub(viewDir.multiplyScalar(d))
      next = p
    }
    next.up.copy(camera.up)
    next.lookAt(target)
    ;(next as THREE.PerspectiveCamera).updateProjectionMatrix?.()
    pendingTarget.current = target
    set({ camera: next as THREE.PerspectiveCamera })
  }, [projection]) // eslint-disable-line react-hooks/exhaustive-deps

  // OrbitControls is rebuilt for the new camera with target (0,0,0): give it back the old target.
  useFrame((_, delta) => {
    const controls = controlsRef.current
    if (pendingTarget.current && controls && controls.object === camera) {
      controls.target.copy(pendingTarget.current)
      camera.lookAt(controls.target)
      controls.update()
      pendingTarget.current = null
    }
    const a = anim.current
    if (!a || !controls) return
    a.t = Math.min(1, a.t + delta / 0.25) // a quarter second, also on a slow machine
    const k = a.t * a.t * (3 - 2 * a.t)
    place(controls, {
      q: a.from.q.clone().slerp(a.to.q, k),
      target: a.from.target.clone().lerp(a.to.target, k),
      dist: a.from.dist * (a.to.dist / a.from.dist) ** k,
      zoom: a.from.zoom * (a.to.zoom / a.from.zoom) ** k,
    })
    if (a.t >= 1) anim.current = null
  })

  const snapRef = useRef<(dir: THREE.Vector3) => void>(() => {})
  snapRef.current = (dir) => {
    const controls = controlsRef.current
    if (!controls) return
    const from = pose(controls)
    moveTo(controls, { ...from, q: viewQuat(dir) }, true)
  }

  const fitRef = useRef<CadCameraHandle['fit']>(() => {})
  fitRef.current = (box, from, animate = true) => {
    const controls = controlsRef.current
    if (!controls) return
    const now = pose(controls)
    const q = from ? viewQuat(from) : now.q
    const { height, depth } = fitExtent(box.size, q, size.width / Math.max(size.height, 1))
    const maxDim = Math.max(...box.size) || 1
    const cam = controls.object as THREE.OrthographicCamera & THREE.PerspectiveCamera
    // Parallel: the zoom sets the scale, the distance only has to clear the part.
    const dist = cam.isOrthographicCamera
      ? maxDim * 3
      : height / (2 * Math.tan((cam.fov * Math.PI) / 360)) + depth / 2
    const zoom = cam.isOrthographicCamera ? (cam.top - cam.bottom) / height : cam.zoom
    cam.near = cam.isOrthographicCamera ? -maxDim * 50 : Math.max(dist / 1000, 1e-4)
    cam.far = cam.isOrthographicCamera ? maxDim * 80 : dist * 10 + maxDim * 10
    moveTo(controls, { q, target: new THREE.Vector3(...box.center), dist, zoom }, animate)
  }

  useImperativeHandle(ref, () => ({
    snapTo: (dir) => snapRef.current(dir),
    fit: (...args) => fitRef.current(...args),
  }), [])

  if (!showCube) return null
  return (
    <GizmoHelper alignment="bottom-right" margin={[70, 70]}>
      <group quaternion={CUBE_TURN}>
      <GizmoViewcube
        faces={CUBE_FACES}
        color="#e2e8f0"
        textColor="#0f172a"
        strokeColor="#475569"
        hoverColor="#f97316"
        opacity={0.95}
        onClick={(e) => {
          e.stopPropagation()
          const obj = e.object as THREE.Object3D
          const dir = obj.position.lengthSq() > 1e-9
            ? obj.position.clone()
            : e.face?.normal?.clone() ?? new THREE.Vector3(0, 0, 1)
          snapRef.current(dir.applyQuaternion(CUBE_TURN))
          return null
        }}
      />
      </group>
    </GizmoHelper>
  )
})
