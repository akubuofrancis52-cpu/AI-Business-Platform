import {
  Activity,
  Bot,
  MessageCircle,
  Users,
} from 'lucide-react'
import { BotifyConversationsTable } from './components/botify-conversations-table'
import './App.css'

const metrics = [
  {
    label: 'Total conversations',
    value: '2,841',
    change: '+12.8%',
    positive: true,
    icon: MessageCircle,
    color: 'violet',
  },
  {
    label: 'Active AI agents',
    value: '08',
    change: '+2 this month',
    positive: true,
    icon: Bot,
    color: 'blue',
  },
  {
    label: 'Customers reached',
    value: '1,294',
    change: '+8.2%',
    positive: true,
    icon: Users,
    color: 'green',
  },
  {
    label: 'Pending handoffs',
    value: '12',
    change: 'Needs attention',
    positive: false,
    icon: Activity,
    color: 'amber',
  },
]

export default function App() {
  return (
    <div className="min-h-screen bg-background text-foreground p-6 md:p-8 space-y-8">
      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold tracking-tight">Botify Command Center</h1>
          <p className="text-muted-foreground">Manage your WhatsApp AI agents, live conversations, and order handoffs.</p>
        </div>
      </div>

      {/* Metrics Grid */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        {metrics.map((metric, i) => {
          const Icon = metric.icon
          return (
            <div key={i} className="rounded-xl border bg-card p-6 shadow-sm space-y-2">
              <div className="flex items-center justify-between text-muted-foreground">
                <span className="text-sm font-medium">{metric.label}</span>
                <Icon className="size-4" />
              </div>
              <div className="flex items-baseline justify-between">
                <span className="text-2xl font-bold">{metric.value}</span>
                <span className={`text-xs font-medium ${metric.positive ? 'text-green-600 dark:text-green-400' : 'text-amber-600 dark:text-amber-400'}`}>
                  {metric.change}
                </span>
              </div>
            </div>
          )
        })}
      </div>

      {/* Integrated Watermelon Data Table Component */}
      <BotifyConversationsTable />
    </div>
  )
}
