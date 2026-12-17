/**
 * Fixed views of a part in car position, the way our CAD data comes:
 * X to the rear of the car, Y to the right, Z up.
 */
import { Matrix4, Quaternion, Vector3 } from 'three'
import { snapUp } from './cadPivot'

export type ViewName = 'front' | 'rear' | 'top' | 'bottom' | 'left' | 'right' | 'iso'

/** `from`: where the eye sits, seen from the middle of the part. */
export const VIEWS: { name: ViewName; label: string; title: string; from: [number, number, number] }[] = [
  { name: 'front', label: 'Front', title: 'Seen from the front of the car', from: [-1, 0, 0] },
  { name: 'rear', label: 'Rear', title: 'Seen from the rear of the car', from: [1, 0, 0] },
  { name: 'left', label: 'Left', title: 'Seen from the left side of the car', from: [0, -1, 0] },
  { name: 'right', label: 'Right', title: 'Seen from the right side of the car', from: [0, 1, 0] },
  { name: 'top', label: 'Top', title: 'Seen from above', from: [0, 0, 1] },
  { name: 'bottom', label: 'Bottom', title: 'Seen from below', from: [0, 0, -1] },
  { name: 'iso', label: 'Iso', title: 'Diagonal from front left above', from: [-1.25, -0.75, 0.9] },
]

export function viewFrom(name: ViewName): Vector3 {
  return new Vector3(...VIEWS.find((v) => v.name === name)!.from).normalize()
}

/** Camera turn for an eye at `from`, upright. */
export function viewQuat(from: Vector3): Quaternion {
  return new Quaternion().setFromRotationMatrix(new Matrix4().lookAt(from, new Vector3(), snapUp(from)))
}

/**
 * How much the window has to show (height, world units) so that a box of
 * `size` fits into it under the turn `q`, and how deep the box is along the view.
 */
export function fitExtent(size: [number, number, number], q: Quaternion, aspect: number, margin = 1.12):
  { height: number; depth: number } {
  const across = (x: number, y: number, z: number) => {
    const a = new Vector3(x, y, z).applyQuaternion(q)
    return Math.abs(a.x) * size[0] + Math.abs(a.y) * size[1] + Math.abs(a.z) * size[2]
  }
  const height = Math.max(across(0, 1, 0), across(1, 0, 0) / Math.max(aspect, 1e-3)) * margin
  return { height: height || 1, depth: across(0, 0, 1) }
}

/** The view cube is drawn for "Y up, front = +Z"; this turn puts its faces on the car axes. */
export const CUBE_TURN = new Quaternion().setFromRotationMatrix(
  new Matrix4().makeBasis(new Vector3(0, -1, 0), new Vector3(0, 0, 1), new Vector3(-1, 0, 0)))
/** Labels in the cube's own order: +X, -X, +Y, -Y, +Z, -Z. */
export const CUBE_FACES = ['Left', 'Right', 'Top', 'Bottom', 'Front', 'Rear']
