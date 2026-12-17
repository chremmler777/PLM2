// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { Vector3 } from 'three'
import { CUBE_FACES, CUBE_TURN, VIEWS, fitExtent, viewFrom, viewQuat } from './cadViews'

const right = (n: Parameters<typeof viewFrom>[0]) => new Vector3(1, 0, 0).applyQuaternion(viewQuat(viewFrom(n)))
const up = (n: Parameters<typeof viewFrom>[0]) => new Vector3(0, 1, 0).applyQuaternion(viewQuat(viewFrom(n)))
const near = (v: Vector3, a: [number, number, number]) => a.forEach((x, i) => expect(v.getComponent(i)).toBeCloseTo(x, 6))

describe('fixed views (X rear, Y right, Z up)', () => {
  it('stand upright; from the front the left side of the car is on the right of the screen', () => {
    for (const n of ['front', 'rear', 'left', 'right'] as const) near(up(n), [0, 0, 1])
    near(right('front'), [0, -1, 0])
    near(right('rear'), [0, 1, 0])
    near(right('left'), [1, 0, 0])
    near(up('top'), [1, 0, 0])
  })

  it('the view cube carries the same names', () => {
    const axes: [number, number, number][] = [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]]
    axes.forEach((a, i) => {
      const view = VIEWS.find((v) => v.label === CUBE_FACES[i])!
      near(new Vector3(...a).applyQuaternion(CUBE_TURN), view.from)
    })
  })

  it('fits by the side that is tight', () => {
    const q = viewQuat(viewFrom('front')) // sees Y wide, Z high
    expect(fitExtent([1, 8, 2], q, 2, 1)).toEqual({ height: expect.closeTo(4, 6), depth: expect.closeTo(1, 6) })
    expect(fitExtent([1, 2, 3], q, 2, 1).height).toBeCloseTo(3, 6)
  })
})
