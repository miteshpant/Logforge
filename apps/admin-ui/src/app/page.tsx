'use client'

import { useState, useEffect } from 'react'
import Link from 'next/link'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { 
  Users, 
  BarChart3, 
  CreditCard, 
  Settings, 
  HelpCircle, 
  Shield,
  DollarSign,
  Database,
  Activity
} from 'lucide-react'
import { apiRequest, fetchTenantStats } from '@/lib/api'
import LicenseCard from '@/components/LicenseCard'

interface PlatformStat {
  title: string
  value: string
  description: string
  icon: any
}

const navigationCards = [
  {
    title: "Tenant Management",
    description: "Onboard and manage tenant accounts",
    href: "/tenants",
    icon: Users,
    color: "bg-blue-50 hover:bg-blue-100"
  },
  {
    title: "Usage Analytics", 
    description: "Monitor usage patterns and billing",
    href: "/usage",
    icon: BarChart3,
    color: "bg-green-50 hover:bg-green-100"
  },
  {
    title: "Billing",
    description: "Bills across tenants, the monthly run, feature rates",
    href: "/billing", 
    icon: CreditCard,
    color: "bg-purple-50 hover:bg-purple-100"
  },
  {
    title: "Features by plan",
    description: "What each subscription tier includes",
    href: "/features",
    icon: Settings,
    color: "bg-orange-50 hover:bg-orange-100"
  },
  {
    title: "Support",
    description: "Answer tenants' support tickets",
    href: "/support",
    icon: HelpCircle,
    color: "bg-yellow-50 hover:bg-yellow-100"
  },
  {
    title: "Admin Users",
    description: "Manage platform administrator accounts",
    href: "/admin-users",
    icon: Shield,
    color: "bg-red-50 hover:bg-red-100"
  }
]

export default function AdminDashboard() {
  const [platformStats, setPlatformStats] = useState<PlatformStat[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let isMounted = true
    let hasStartedFetch = false
    
    const fetchPlatformStats = async () => {
      // Prevent duplicate fetches in React Strict Mode
      if (hasStartedFetch) return
      hasStartedFetch = true
      
      try {
        setLoading(true)
        
        // Use actual APIs from the user story
        const month = new Date().toISOString().slice(0, 7)
        const [healthData, tenantStatsData, licenseData, billsData] = await Promise.all([
          apiRequest('/health').catch(e => ({ status: 'error', services: {} })),
          apiRequest('/v1/tenants/stats').catch(e => ({ total_tenants: 0, active_tenants: 0 })),
          apiRequest('/v1/admin/license').catch(e => null),
          apiRequest(`/v1/admin/billing/bills?limit=2000&period=${month}`).catch(e => null)
        ])
        
        // Only update state if component is still mounted
        if (!isMounted) return
        
        const totalTenants = tenantStatsData.total_tenants || 0
        const activeTenants = tenantStatsData.active_tenants || 0
        
        // API health, from the health check
        const isHealthy = healthData.status === 'healthy'
        // Real numbers only: the ingest meter (last 30 days) and this month's bills.
        const ingestedGb = licenseData ? licenseData.usage.daily.reduce((t: number, d: any) => t + d.gb, 0) : null
        const billed = billsData
          ? Object.entries(billsData.totals as Record<string, number>)
              .map(([c, t]) => new Intl.NumberFormat('en-US', { style: 'currency', currency: c, maximumFractionDigits: 0 }).format(t))
              .join(' + ') || '$0'
          : 'Unavailable'

        setPlatformStats([
          {
            title: "Active Tenants",
            value: activeTenants.toString(),
            description: "Currently active tenants",
            icon: Users
          },
          {
            title: "Billed this month",
            value: billed,
            description: "Bills generated for this month",
            icon: DollarSign
          },
          {
            title: "Ingested, last 30 days",
            value: ingestedGb === null ? 'Unavailable' : ingestedGb >= 1024 ? `${(ingestedGb / 1024).toFixed(2)} TB` : `${ingestedGb.toFixed(2)} GB`,
            description: "Measured by the ingest meter",
            icon: Database
          },
          {
            title: "API status",
            value: isHealthy ? 'Healthy' : 'Degraded',
            description: "From the API health check",
            icon: Activity
          }
        ])
        
      } catch (error) {
        if (!isMounted) return
        
        console.error('Failed to fetch platform statistics:', error)
        setPlatformStats([
          { title: "Active Tenants", value: "0", description: "API Error", icon: Users },
          { title: "Monthly Revenue", value: "$0", description: "API Error", icon: DollarSign },
          { title: "Total Data", value: "0TB", description: "API Error", icon: Database },
          { title: "System Health", value: "Error", description: "Check API connection", icon: Activity }
        ])
      } finally {
        if (isMounted) {
          setLoading(false)
        }
      }
    }

    fetchPlatformStats()

    // Cleanup function to prevent state updates if component unmounts
    return () => {
      isMounted = false
    }
  }, []) // Empty dependency array ensures this only runs once

  return (
    <div className="space-y-8">
      {/* Header */}
      <div className="space-y-2">
        <h1 className="text-3xl font-bold text-gray-900">Platform Dashboard</h1>
        <p className="text-gray-600">Monitor platform health, manage tenants, and oversee operations</p>
      </div>

      {/* Platform Statistics */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {loading ? (
          // Loading skeleton
          [1, 2, 3, 4].map((i) => (
            <Card key={i} className="bg-white p-4 rounded-lg shadow">
              <CardContent className="p-0">
                <div className="flex items-center space-x-2">
                  <div className="h-4 w-4 bg-gray-200 rounded" />
                  <div className="flex flex-col">
                    <span className="text-sm text-gray-400">Loading...</span>
                    <span className="text-2xl font-bold text-gray-400">-</span>
                  </div>
                </div>
              </CardContent>
            </Card>
          ))
        ) : (
          platformStats.map((stat) => {
            const Icon = stat.icon
            return (
              <Card key={stat.title} className="bg-white p-4 rounded-lg shadow">
                <CardContent className="p-0">
                  <div className="flex items-center space-x-2">
                    <Icon className="h-4 w-4 text-gray-500" />
                    <div className="flex flex-col">
                      <span className="text-sm text-gray-500">{stat.title}</span>
                      <span className="text-2xl font-bold text-gray-900">{stat.value}</span>
                    </div>
                  </div>
                </CardContent>
              </Card>
            )
          })
        )}
      </div>

      {/* Free tier and license (LICENSING.md) */}
      <LicenseCard />

      {/* Navigation Grid */}
      <div className="grid grid-cols-1 gap-6 sm:grid-cols-2 lg:grid-cols-3">
        {navigationCards.map((card) => {
          const Icon = card.icon
          return (
            <Link key={card.title} href={card.href}>
              <Card className={`${card.color} transition-colors cursor-pointer border-0 h-full`}>
                <CardHeader>
                  <div className="flex items-center space-x-2">
                    <Icon className="h-6 w-6 text-gray-700" />
                    <CardTitle className="text-gray-900">{card.title}</CardTitle>
                  </div>
                  <CardDescription className="text-gray-600">
                    {card.description}
                  </CardDescription>
                </CardHeader>
              </Card>
            </Link>
          )
        })}
      </div>
    </div>
  )
}