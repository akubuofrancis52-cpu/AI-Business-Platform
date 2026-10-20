'use client'

import { useState } from 'react'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Badge } from '@/components/ui/badge'
import { GoCheckCircleFill, GoAlertFill } from 'react-icons/go'
import { cn } from '@/lib/utils'

type Density = 'compact' | 'standard' | 'flexible'
type ConversationStatus = 'ai_replied' | 'needs_review' | 'resolved'

type BotifyConversation = {
  id: string
  clientInitials: string
  clientName: string
  businessName: string
  lastMessage: string
  time: string
  status: ConversationStatus
}

const conversationsData: readonly BotifyConversation[] = [
  {
    id: 'CONV-101',
    clientInitials: 'AM',
    clientName: 'Amélie Mensah',
    businessName: 'Le Petit Bistro',
    lastMessage: 'Can I order two chicken sandwiches?',
    time: '2 min ago',
    status: 'ai_replied'
  },
  {
    id: 'CONV-102',
    clientInitials: 'JK',
    clientName: 'Jean Koffi',
    businessName: 'Urban Bites',
    lastMessage: 'What time do you close today?',
    time: '8 min ago',
    status: 'ai_replied'
  },
  {
    id: 'CONV-103',
    clientInitials: 'SD',
    clientName: 'Sarah Dossou',
    businessName: 'Le Petit Bistro',
    lastMessage: 'I need help with my previous order.',
    time: '14 min ago',
    status: 'needs_review'
  },
  {
    id: 'CONV-104',
    clientInitials: 'PA',
    clientName: 'Paul Adjovi',
    businessName: 'Urban Bites',
    lastMessage: 'Merci, je confirme la commande.',
    time: '21 min ago',
    status: 'resolved'
  }
]

export function BotifyConversationsTable() {
  const [density, setDensity] = useState<Density>('standard')

  const densityPadding = {
    compact: 'py-1.5 px-3',
    standard: 'py-3 px-4',
    flexible: 'py-4 px-6'
  }[density]

  const renderStatusBadge = (status: ConversationStatus) => {
    switch (status) {
      case 'ai_replied':
        return (
          <Badge variant="outline" className="rounded-sm border-green-600 bg-green-600/10 text-green-600 dark:border-green-400 dark:bg-green-400/10 dark:text-green-400">
            <GoCheckCircleFill className="size-3 mr-1" /> AI Replied
          </Badge>
        )
      case 'needs_review':
        return (
          <Badge variant="outline" className="rounded-sm border-amber-600 bg-amber-600/10 text-amber-600 dark:border-amber-400 dark:bg-amber-400/10 dark:text-amber-400">
            <GoAlertFill className="size-3 mr-1" /> Needs Review
          </Badge>
        )
      case 'resolved':
        return (
          <Badge variant="outline" className="rounded-sm border-blue-600 bg-blue-600/10 text-blue-600 dark:border-blue-400 dark:bg-blue-400/10 dark:text-blue-400">
            <GoCheckCircleFill className="size-3 mr-1" /> Resolved
          </Badge>
        )
    }
  }

  return (
    <div className="space-y-4 rounded-xl border bg-card p-6 shadow-sm">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-lg font-semibold">Live WhatsApp Conversations</h3>
          <p className="text-sm text-muted-foreground">Monitor AI agent handoffs and live customer interactions.</p>
        </div>
        <div className="flex items-center gap-2">
          <Select value={density} onValueChange={(val) => setDensity(val as Density)}>
            <SelectTrigger className="w-[140px]">
              <SelectValue placeholder="Density" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="compact">Compact</SelectItem>
              <SelectItem value="standard">Standard</SelectItem>
              <SelectItem value="flexible">Flexible</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      <div className="rounded-md border overflow-hidden">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Customer</TableHead>
              <TableHead>Business Agent</TableHead>
              <TableHead>Latest Message</TableHead>
              <TableHead>Time</TableHead>
              <TableHead>Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {conversationsData.map((conv) => (
              <TableRow key={conv.id} className={cn(densityPadding, "transition-colors")}>
                <TableCell className="font-medium flex items-center gap-2">
                  <span className="flex h-8 w-8 items-center justify-center rounded-full bg-muted text-xs font-semibold">
                    {conv.clientInitials}
                  </span>
                  {conv.clientName}
                </TableCell>
                <TableCell>{conv.businessName}</TableCell>
                <TableCell className="text-muted-foreground max-w-[250px] truncate">{conv.lastMessage}</TableCell>
                <TableCell className="text-xs text-muted-foreground">{conv.time}</TableCell>
                <TableCell>{renderStatusBadge(conv.status)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}
