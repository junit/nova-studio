import React from 'react'

export const lazyComponent = (loader: () => Promise<{ default: React.ComponentType<any> }>) => {
  if (typeof React.lazy === 'function') return React.lazy(loader)
  return (() => null) as React.ComponentType<any>
}

interface ErrorBoundaryState {
  hasError: boolean
  message: string
}

class ErrorBoundaryImpl extends React.Component<
  { children: React.ReactNode },
  ErrorBoundaryState
> {
  state: ErrorBoundaryState = { hasError: false, message: '' }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    return {
      hasError: true,
      message: error instanceof Error ? error.message : '页面渲染异常',
    }
  }

  componentDidCatch(error: unknown) {
    console.error('[PanelErrorBoundary]', error)
  }

  render() {
    if (this.state.hasError) {
      return React.createElement(
        'div',
        {
          className:
            'flex h-full min-h-32 flex-col items-center justify-center gap-3 p-6 text-center text-xs text-slate-600 dark:text-slate-300',
        },
        React.createElement(
          'div',
          { className: 'font-semibold text-rose-600 dark:text-rose-400' },
          '模块加载或渲染失败'
        ),
        React.createElement(
          'div',
          { className: 'max-w-md break-words text-[11px] text-slate-500 dark:text-slate-400' },
          this.state.message || '请重试或刷新页面'
        ),
        React.createElement(
          'button',
          {
            type: 'button',
            onClick: () => this.setState({ hasError: false, message: '' }),
            className:
              'rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer',
          },
          '重试加载'
        )
      )
    }
    return this.props.children
  }
}

export const PanelErrorBoundary: React.ComponentType<{ children: React.ReactNode }> =
  ErrorBoundaryImpl

export const LazyBoundary = ({
  children,
  fallback = null,
}: {
  children: React.ReactNode
  fallback?: React.ReactNode
}) => {
  // React.Suspense is a Symbol (Symbol.for('react.suspense')), not a function.
  if (React.Suspense) {
    return React.createElement(React.Suspense, { fallback }, children)
  }
  return React.createElement(React.Fragment, null, children)
}
