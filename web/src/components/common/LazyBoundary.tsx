import React from 'react'

export const lazyComponent = (loader: () => Promise<{ default: React.ComponentType<any> }>) => {
  if (typeof React.lazy === 'function') return React.lazy(loader)
  return (() => null) as React.ComponentType<any>
}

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
