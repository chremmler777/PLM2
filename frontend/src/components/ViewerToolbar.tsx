
import { VIEWS, type ViewName } from '../lib/cadViews'

interface ViewerToolbarProps {
  viewMode: 'solid' | 'wireframe'
  onViewModeChange: (mode: 'solid' | 'wireframe') => void
  showGrid: boolean
  onShowGridChange: (show: boolean) => void
  isFullscreen: boolean
  onFullscreenToggle: () => void
  isMeasuring: boolean
  onMeasureToggle: () => void
  isCutPlaneActive: boolean
  onCutPlaneToggle: () => void
  /** Fixed view, or null = fit the part into the window without turning it. */
  onView: (name: ViewName | null) => void
  showEdges: boolean
  onShowEdgesChange: (show: boolean) => void
  /** Parallel (CAD default) or perspective projection. */
  projection?: 'ortho' | 'persp'
  onProjectionToggle?: () => void
}

export default function ViewerToolbar({
  viewMode,
  onViewModeChange,
  showGrid,
  onShowGridChange,
  isFullscreen,
  onFullscreenToggle,
  isMeasuring,
  onMeasureToggle,
  isCutPlaneActive,
  onCutPlaneToggle,
  onView,
  showEdges,
  onShowEdgesChange,
  projection,
  onProjectionToggle,
}: ViewerToolbarProps) {
  return (
    <div className="bg-slate-800 px-3 py-2 flex items-center gap-2 border-b border-slate-700 flex-wrap">
      {/* View Mode Toggle */}
      <div className="flex gap-1 border-r border-slate-700 pr-3">
        <button
          onClick={() => onViewModeChange('solid')}
          className={`px-3 py-1 text-xs font-medium rounded transition-colors ${
            viewMode === 'solid'
              ? 'bg-blue-600 text-white'
              : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
          }`}
          title="Solid view"
        >
          Solid
        </button>
        <button
          onClick={() => onViewModeChange('wireframe')}
          className={`px-3 py-1 text-xs font-medium rounded transition-colors ${
            viewMode === 'wireframe'
              ? 'bg-blue-600 text-white'
              : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
          }`}
          title="Wireframe view"
        >
          Wireframe
        </button>
      </div>

      {/* Edges and Grid Toggle */}
      <label className="flex items-center gap-1 cursor-pointer text-xs" title="Show the part edges">
        <input
          type="checkbox"
          checked={showEdges}
          onChange={(e) => onShowEdgesChange(e.target.checked)}
          className="w-3 h-3"
        />
        <span className="text-slate-400">Edges</span>
      </label>
      <label className="flex items-center gap-1 cursor-pointer text-xs border-r border-slate-700 pr-3">
        <input
          type="checkbox"
          checked={showGrid}
          onChange={(e) => onShowGridChange(e.target.checked)}
          className="w-3 h-3"
        />
        <span className="text-slate-400">Grid</span>
      </label>

      {/* Measure Button */}
      <button
        onClick={onMeasureToggle}
        className={`px-3 py-1 text-xs font-medium rounded transition-colors ${
          isMeasuring
            ? 'bg-green-600 text-white'
            : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
        }`}
        title="Point-to-point measurement (click two points)"
      >
        📏 Measure
      </button>

      {/* Cut Plane Button */}
      <button
        onClick={onCutPlaneToggle}
        className={`px-3 py-1 text-xs font-medium rounded transition-colors ${
          isCutPlaneActive
            ? 'bg-orange-600 text-white'
            : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
        }`}
        title="Cut plane / cross-section"
      >
        ✂️ Cut
      </button>

      {/* Fixed views (car position) and Fit */}
      <div role="group" aria-label="Views" className="flex flex-wrap gap-1 border-x border-slate-700 px-3">
        {VIEWS.map((v) => (
          <button
            key={v.name}
            onClick={() => onView(v.name)}
            className="px-2 py-1 text-xs font-medium rounded bg-slate-700 text-slate-300 hover:bg-slate-600 transition-colors"
            title={v.title}
          >
            {v.label}
          </button>
        ))}
        <button
          onClick={() => onView(null)}
          className="px-2 py-1 text-xs font-medium rounded bg-slate-700 text-slate-300 hover:bg-slate-600 transition-colors"
          title="Show the whole part without turning it"
        >
          Fit
        </button>
      </div>

      {/* Projection: parallel like CAD, or perspective */}
      {onProjectionToggle && (
        <button
          onClick={onProjectionToggle}
          className="px-3 py-1 text-xs font-medium rounded bg-slate-700 text-slate-300 hover:bg-slate-600 transition-colors"
          title={projection === 'ortho'
            ? 'Parallel projection (like CAD). Click for perspective'
            : 'Perspective projection. Click for parallel (like CAD)'}
        >
          {projection === 'ortho' ? '⬜ Parallel' : '🔺 Perspective'}
        </button>
      )}

      {/* Fullscreen Button */}
      <button
        onClick={onFullscreenToggle}
        className={`px-3 py-1 text-xs font-medium rounded transition-colors ${
          isFullscreen
            ? 'bg-blue-600 text-white'
            : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
        }`}
        title="Toggle fullscreen (F)"
      >
        {isFullscreen ? '⛔ Exit' : '⛶ Fullscreen'}
      </button>

      {/* Spacer */}
      <div className="flex-1" />

      {/* Instructions */}
      <span
        className="text-xs text-slate-400 cursor-help"
        title={[
          'Left or middle drag: rotate about the point you grab',
          'Scroll: zoom at the cursor',
          'Right drag or Shift + middle: pan',
          'View cube (bottom right): views',
          'Keys: F fullscreen, S solid, W wireframe, G grid, M measure, C cut, Esc close',
        ].join('\n')}
      >
        🖱️ Mouse and keys
      </span>
    </div>
  )
}
