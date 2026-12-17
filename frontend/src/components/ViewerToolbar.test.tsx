import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import ViewerToolbar from './ViewerToolbar'

describe('ViewerToolbar', () => {
  it('offers the fixed views, Fit without turning, and the edges switch', () => {
    const onView = vi.fn(), onEdges = vi.fn(), no = () => {}
    render(<ViewerToolbar viewMode="solid" onViewModeChange={no} showGrid onShowGridChange={no} showEdges onShowEdgesChange={onEdges}
      isFullscreen={false} onFullscreenToggle={no} isMeasuring={false} onMeasureToggle={no} isCutPlaneActive={false} onCutPlaneToggle={no} onView={onView} />)
    for (const n of ['Front', 'Rear', 'Left', 'Right', 'Top', 'Bottom', 'Iso', 'Fit']) fireEvent.click(screen.getByRole('button', { name: n }))
    expect(onView.mock.calls.map((c) => c[0])).toEqual(['front', 'rear', 'left', 'right', 'top', 'bottom', 'iso', null])
    fireEvent.click(screen.getByLabelText('Edges'))
    expect(onEdges).toHaveBeenCalledWith(false)
  })
})
