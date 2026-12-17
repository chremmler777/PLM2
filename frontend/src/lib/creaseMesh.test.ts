// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { BoxGeometry, CylinderGeometry, Matrix4 } from 'three'
import { creaseMesh, weldVertices } from './creaseMesh'

const arrays = (g: BoxGeometry | CylinderGeometry) => ({
  pos: new Float32Array(g.attributes.position.array), index: new Uint32Array(g.index!.array),
})

describe('weldVertices', () => {
  it('matches corners of neighbour faces, also across a cell wall and far from the origin', () => {
    const pos = new Float32Array([3842.0799, 0, 0, 3842.0801, 0, 0, 3842.2, 0, 0])
    const { ids, count } = weldVertices(pos)
    expect(count).toBe(2)
    expect(ids[0]).toBe(ids[1])
    expect(ids[2]).not.toBe(ids[0])
  })
})

describe('creaseMesh', () => {
  it('draws the 12 edges of a box (its faces share no vertices) and keeps the flat normals', () => {
    const g = new BoxGeometry(10, 20, 30)
    const { pos, index } = arrays(g)
    const r = creaseMesh(pos, index)
    expect(r.edges.length / 6).toBe(12)
    expect(r.normals.length).toBe(pos.length)
    r.normals.forEach((x, i) => expect(x).toBeCloseTo(g.attributes.normal.array[i], 5))
  })

  it('draws no edge diagonal or facet line inside a curved face, only the two rims of a cylinder', () => {
    // Half a cylinder side with 4 facets: each bends 45 degrees, still one CAD face. A full one closes on
    // itself in a seam with its own vertices; with facets as fine as the converter's it stays hidden.
    const half = arrays(new CylinderGeometry(5, 5, 10, 4, 1, true, 0, Math.PI))
    expect(creaseMesh(half.pos, half.index).edges.length / 6).toBe(10) // outline only, no facet line
    const { pos, index } = arrays(new CylinderGeometry(5, 5, 10, 16, 1))
    const r = creaseMesh(pos, index)
    for (let i = 0; i < r.edges.length; i += 6) expect(r.edges[i + 1]).toBeCloseTo(r.edges[i + 4], 5)
    expect(r.edges.length / 6).toBe(32)
  })

  it('smooths over the seam of two tangent faces and draws nothing there', () => {
    const half = new CylinderGeometry(5, 5, 10, 16, 1, true, 0, Math.PI / 2)
    const a = arrays(half)
    const b = arrays(half.clone().applyMatrix4(new Matrix4().makeRotationY(Math.PI / 2)) as CylinderGeometry)
    const n = a.pos.length / 3
    const pos = new Float32Array([...a.pos, ...b.pos])
    const r = creaseMesh(pos, new Uint32Array([...a.index, ...Array.from(b.index, (i) => i + n)]))
    // seam vertices: x = 5, z = 0
    for (let v = 0; v < pos.length / 3; v++) {
      if (Math.abs(pos[v * 3 + 2]) < 1e-4 && pos[v * 3] > 4.9) expect(r.normals[v * 3]).toBeCloseTo(1, 3)
    }
    for (let i = 0; i < r.edges.length; i += 6) {
      const seam = [2, 5].every((k) => Math.abs(r.edges[i + k]) < 1e-4) && r.edges[i] > 4.9
      expect(seam).toBe(false)
    }
  })

  it('draws the outline of an open surface', () => {
    const pos = new Float32Array([0, 0, 0, 10, 0, 0, 10, 10, 0, 0, 10, 0])
    expect(creaseMesh(pos, new Uint32Array([0, 1, 2, 0, 2, 3])).edges.length / 6).toBe(4)
  })
})
