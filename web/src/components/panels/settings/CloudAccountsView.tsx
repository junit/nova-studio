import React, { useEffect, useState } from 'react'
import { useApiStore } from '@/stores/apiStore'
import { CloudAccountsTab } from '../connect/CloudAccountsTab'

interface CloudAccountsViewProps {
  focusProfileId?: string
  onClearFocusProfile?: () => void
  onOpenService: (serviceId: string) => void
}

export const CloudAccountsView: React.FC<CloudAccountsViewProps> = ({
  focusProfileId,
  onClearFocusProfile,
  onOpenService,
}) => {
  const {
    unifiedProviderProfiles,
    unifiedServiceEnvs,
    cloudServices,
    fetchUnifiedEnvironments,
    fetchServices,
    showToast,
  } = useApiStore()
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [feedback, setFeedback] = useState<{ type: 'success' | 'error'; message: string } | null>(null)

  const refresh = async () => {
    setIsRefreshing(true)
    try {
      await Promise.all([fetchUnifiedEnvironments(), fetchServices()])
    } finally {
      setIsRefreshing(false)
    }
  }

  useEffect(() => {
    void refresh()
  }, [])

  return (
    <div className="h-full">
      <CloudAccountsTab
        profiles={unifiedProviderProfiles}
        serviceEnvs={unifiedServiceEnvs}
        services={cloudServices}
        focusProfileId={focusProfileId}
        onClearFocusProfile={onClearFocusProfile}
        onRefreshProfiles={refresh}
        isRefreshing={isRefreshing}
        onOpenService={onOpenService}
        feedback={feedback}
        setFeedback={setFeedback}
        showToast={showToast}
      />
    </div>
  )
}
