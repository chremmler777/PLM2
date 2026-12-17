/**
 * Part edges and smooth shading for converted CAD meshes, worked out in the
 * browser from the stored .glb (no CAD file has to be converted again).
 *
 * The converter meshes every CAD face on its own, so neighbouring faces do not
 * share vertices: the glb knows neither where the part has a real edge nor that
 * two tangent faces belong together (they show a shading seam). Here the
 * vertices are matched by position, then
 *  - an edge is drawn where two CAD faces meet at more than CREASE_DEG, or
 *    where the surface ends (surface models). Never inside one CAD face: the
 *    coarse facets of a small radius bend a lot too, but are no edge;
 *  - a vertex normal is the mean of its own CAD face and of the neighbour faces
 *    within CREASE_DEG.
 *
 * Vertex count and index stay untouched: measuring (hole rims, corner snaps)
 * reads them. Plain typed arrays only, so it runs in a worker.
 */

/** Two faces meet at more than this: a visible edge. Above one facet step of a coarse round face (29 degrees, where it closes on itself). */
export const CREASE_DEG = 30
/** Vertices closer than this (model units, mm) are the same corner. */
export const WELD_TOL = 0.01

export interface CreaseResult {
  /** Line segments, xyz xyz per edge. */
  edges: Float32Array
  /** One normal per input vertex. */
  normals: Float32Array
}

/** For every vertex the number of the corner it belongs to (vertices within `tol` of each other). */
export function weldVertices(pos: Float32Array, tol = WELD_TOL): { ids: Int32Array; count: number } {
  const n = pos.length / 3
  const ids = new Int32Array(n)
  // Cells much larger than the tolerance: only a vertex near a cell wall has to look next door.
  const cell = tol * 8
  let size = 16
  while (size < n * 2) size *= 2
  const head = new Int32Array(size).fill(-1)
  const next = new Int32Array(n)
  const rep = new Int32Array(n) // corner -> its first vertex
  const hash = (x: number, y: number, z: number) =>
    (Math.imul(x, 73856093) ^ Math.imul(y, 19349663) ^ Math.imul(z, 83492791)) & (size - 1)
  const t2 = tol * tol
  let count = 0
  for (let i = 0; i < n; i++) {
    const x = pos[i * 3], y = pos[i * 3 + 1], z = pos[i * 3 + 2]
    const x0 = Math.floor((x - tol) / cell), x1 = Math.floor((x + tol) / cell)
    const y0 = Math.floor((y - tol) / cell), y1 = Math.floor((y + tol) / cell)
    const z0 = Math.floor((z - tol) / cell), z1 = Math.floor((z + tol) / cell)
    let found = -1
    for (let a = x0; a <= x1 && found < 0; a++) for (let b = y0; b <= y1 && found < 0; b++) for (let c = z0; c <= z1 && found < 0; c++) {
      for (let k = head[hash(a, b, c)]; k >= 0; k = next[k]) {
        const r = rep[k] * 3
        const dx = pos[r] - x, dy = pos[r + 1] - y, dz = pos[r + 2] - z
        if (dx * dx + dy * dy + dz * dz <= t2) { found = k; break }
      }
    }
    if (found < 0) {
      found = count++
      rep[found] = i
      const h = hash(Math.floor(x / cell), Math.floor(y / cell), Math.floor(z / cell))
      next[found] = head[h]
      head[h] = found
    }
    ids[i] = found
  }
  return { ids, count }
}

export function creaseMesh(pos: Float32Array, index: Uint32Array | Uint16Array, creaseDeg = CREASE_DEG): CreaseResult {
  const nv = pos.length / 3
  const nt = Math.floor(index.length / 3)
  const cos = Math.cos((creaseDeg * Math.PI) / 180)
  const { ids, count } = weldVertices(pos)

  // Face normals and areas. A needle thinner than the file's number precision has no usable direction.
  const fn = new Float32Array(nt * 3)
  const area = new Float32Array(nt)
  for (let t = 0; t < nt; t++) {
    const a = index[t * 3] * 3, b = index[t * 3 + 1] * 3, c = index[t * 3 + 2] * 3
    const ux = pos[b] - pos[a], uy = pos[b + 1] - pos[a + 1], uz = pos[b + 2] - pos[a + 2]
    const vx = pos[c] - pos[a], vy = pos[c + 1] - pos[a + 1], vz = pos[c + 2] - pos[a + 2]
    const wx = vx - ux, wy = vy - uy, wz = vz - uz
    const x = uy * vz - uz * vy, y = uz * vx - ux * vz, z = ux * vy - uy * vx
    const l = Math.hypot(x, y, z)
    const longest = Math.sqrt(Math.max(ux * ux + uy * uy + uz * uz, vx * vx + vy * vy + vz * vz, wx * wx + wy * wy + wz * wz))
    if (l <= longest * WELD_TOL * 0.5) continue // height below half the tolerance: area stays 0
    fn[t * 3] = x / l; fn[t * 3 + 1] = y / l; fn[t * 3 + 2] = z / l
    area[t] = l / 2
  }

  // Triangles around each corner (compressed lists).
  const start = new Int32Array(count + 1)
  for (let i = 0; i < nt * 3; i++) start[ids[index[i]] + 1]++
  for (let i = 0; i < count; i++) start[i + 1] += start[i]
  const fill = start.slice(0, count)
  const around = new Int32Array(nt * 3)
  for (let t = 0; t < nt; t++) for (let k = 0; k < 3; k++) around[fill[ids[index[t * 3 + k]]]++] = t

  // Own direction of each vertex: its own CAD face only.
  const own = new Float32Array(nv * 3)
  for (let t = 0; t < nt; t++) for (let k = 0; k < 3; k++) {
    const v = index[t * 3 + k] * 3
    own[v] += fn[t * 3] * area[t]; own[v + 1] += fn[t * 3 + 1] * area[t]; own[v + 2] += fn[t * 3 + 2] * area[t]
  }
  const normals = new Float32Array(nv * 3)
  for (let v = 0; v < nv; v++) {
    const l = Math.hypot(own[v * 3], own[v * 3 + 1], own[v * 3 + 2])
    const c = ids[v]
    let sx = 0, sy = 0, sz = 0
    const ox = own[v * 3] / (l || 1), oy = own[v * 3 + 1] / (l || 1), oz = own[v * 3 + 2] / (l || 1)
    for (let q = start[c]; q < start[c + 1]; q++) {
      const t = around[q], x = fn[t * 3], y = fn[t * 3 + 1], z = fn[t * 3 + 2]
      const sameFace = index[t * 3] === v || index[t * 3 + 1] === v || index[t * 3 + 2] === v
      if (l > 0 && !sameFace && x * ox + y * oy + z * oz <= cos) continue
      sx += x * area[t]; sy += y * area[t]; sz += z * area[t]
    }
    let m = Math.hypot(sx, sy, sz)
    if (m < 1e-12) { sx = ox; sy = oy; sz = oz; m = l > 0 ? 1 : 0 }
    normals[v * 3] = m ? sx / m : 0; normals[v * 3 + 1] = m ? sy / m : 1; normals[v * 3 + 2] = m ? sz / m : 0
  }

  // Edges: each one is looked at once, from its lower corner.
  const out: number[] = []
  const done = new Int32Array(count).fill(-1) // neighbour corner -> last corner that handled it
  const corner = (t: number, k: number) => ids[index[t * 3 + k]]
  const apart = (s: number, t: number) => fn[s * 3] * fn[t * 3] + fn[s * 3 + 1] * fn[t * 3 + 1] + fn[s * 3 + 2] * fn[t * 3 + 2]
  for (let a = 0; a < count; a++) {
    for (let q = start[a]; q < start[a + 1]; q++) {
      const t = around[q]
      for (let k = 0; k < 3; k++) {
        const b = corner(t, k)
        if (b <= a || done[b] === a) continue
        done[b] = a
        // the triangles with both corners
        let faces = 0, t0 = -1, sharp = false, va = -1, vb = -1, ta = -1, tb = -1
        for (let r = start[a]; r < start[a + 1]; r++) {
          const s = around[r]
          const c0 = corner(s, 0), c1 = corner(s, 1), c2 = corner(s, 2)
          if (c0 === c1 || c1 === c2 || c2 === c0) continue // collapsed
          const kb = c0 === b ? 0 : c1 === b ? 1 : c2 === b ? 2 : -1
          if (kb < 0) continue
          faces++
          const ia = index[s * 3 + (c0 === a ? 0 : c1 === a ? 1 : 2)], ib = index[s * 3 + kb]
          if (va < 0) { va = ia; vb = ib }
          if (area[s] === 0) continue
          if (t0 < 0) { t0 = s; ta = ia; tb = ib }
          else if ((ia !== ta || ib !== tb) && apart(t0, s) < cos) sharp = true
        }
        if (faces === 1 || sharp) {
          out.push(pos[va * 3], pos[va * 3 + 1], pos[va * 3 + 2], pos[vb * 3], pos[vb * 3 + 1], pos[vb * 3 + 2])
        }
      }
    }
  }
  return { edges: new Float32Array(out), normals }
}
