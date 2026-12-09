import React from 'react'
import { Box, Typography, Button } from '@mui/material'
import { colors } from '../../theme'

interface Props {
  children?: React.ReactNode
}

interface State {
  hasError: boolean
  error: Error | null
}

export default class ErrorBoundary extends React.Component<Props, State> {
  constructor(props: Props) {
    super(props)
    this.state = { hasError: false, error: null }
  }

  static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error }
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    console.error('ErrorBoundary caught:', error, info)
  }

  render() {
    if (this.state.hasError) {
      return (
        <Box sx={{ p: 3, bgcolor: colors.bg, minHeight: '100vh', color: colors.text }}>
          <Typography variant="h5" sx={{ color: colors.danger, mb: 2 }}>
            页面渲染出错
          </Typography>
          <Typography sx={{ mb: 2, fontFamily: 'monospace', fontSize: 13, whiteSpace: 'pre-wrap' }}>
            {this.state.error?.message}
          </Typography>
          <Button variant="contained" onClick={() => window.location.reload()}>
            刷新页面
          </Button>
        </Box>
      )
    }
    return this.props.children
  }
}