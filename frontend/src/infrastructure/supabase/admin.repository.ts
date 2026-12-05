import { supabase } from './client';
import type { Member, Profile, Payment, MemberDayPass, Plan, GymConfig, PlanGroupPricing, UserRole, RegisterGroupPaymentData } from '../../domain/member/member.types';


export interface ManualPaymentData {
  member_id: string;
  plan: string;
  amount: number;
  method: 'cash' | 'nequi' | 'daviplata' | 'bold' | 'other' | 'mixed' | string;
  notes?: string;
  profile_id?: string;
  start_date?: string | null;   // YYYY-MM-DD
  end_date?: string | null;     // YYYY-MM-DD
  initial_days_used?: number | null;
  splits?: { method: string; amount: number }[];
}

export interface ManualPaymentResult extends Payment {
  is_future_activation?: boolean;
  current_access_active?: boolean;
  current_access_until?: string | null;
}

export interface MemberWithProfile extends Member {
  profiles: Pick<Profile, 'full_name' | 'email' | 'phone'> | null;
}

export interface SearchResult {
  profile_id: string;
  full_name: string | null;
  email: string | null;
  phone: string | null;
  member_id: string | null;
  member_status: string | null;
  member_plan: string | null;
  card_no: string | null;
  end_date: string | null;
}

export interface CreateMemberData {
  fullName: string;
  email: string;
  phone?: string;
  plan: string;
  paymentMethod: 'cash' | 'nequi' | 'daviplata' | 'bold' | 'other' | string;
  amount: number;
  start_date?: string | null;  // YYYY-MM-DD
  end_date?: string | null;    // YYYY-MM-DD
  initial_days_used?: number | null;
  splits?: { method: string; amount: number }[];
}

export interface UpdateMemberData {
  fullName?: string;
  email?: string;
  phone?: string | null;
  status?: 'active' | 'expired' | 'suspended';
  plan?: string | null;
  end_date?: string | null;
  start_date?: string | null;
  card_no?: string | null;
  zkteco_user_id?: string | null;
}

export interface AssignChipData {
  member_id: string;
  card_no: string;
  full_name: string;
  sn?: string;
}

export interface MembersPageFilters {
  search?: string;
  status_filter?: 'active' | 'expired' | 'suspended' | 'no_chip' | '';
  page: number;
  page_size?: number;
}

export interface MembersPageResponse {
  members: MemberWithProfile[];
  total: number;
  page: number;
  page_size: number;
  without_chip_count: number;
}

export interface PaymentsPageFilters {
  method?: string;
  date_from?: string; // YYYY-MM-DD
  date_to?: string;   // YYYY-MM-DD
  page: number;
  page_size?: number;
}

export interface PaymentsPageResponse {
  payments: any[];
  total: number;
  page: number;
  page_size: number;
}

export interface AccessLogsFilters {
  card_no?: string;
  name?: string;
  event_type?: 'granted' | 'denied' | 'unknown' | '';
  date_from?: string; // YYYY-MM-DD
  date_to?: string;   // YYYY-MM-DD
  page?: number;
  page_size?: number;
}

export interface AccessLogEntry {
  id: string;
  member_id: string | null;
  full_name: string;
  card_no: string;
  event_type: 'granted' | 'denied' | 'unknown';
  timestamp: string;
  zkteco_user_id: string | null;
  sn: string | null;
}

export interface AccessLogsResponse {
  status: string;
  page: number;
  page_size: number;
  total: number;
  results: AccessLogEntry[];
}

export interface MemberDetail {
  member: MemberWithProfile;
  payments: Payment[];
  dayPass: MemberDayPass | null;
}

export interface DashboardMetrics {
  totalActiveMembers: number;
  monthlyRevenue: number;
  expiringThisWeek: MemberWithProfile[];
  newMembersThisMonth: number;
  revenueByMonth: { name: string; revenue: number }[];
  planDistribution: { name: string; value: number }[];
  paymentMethodDistribution: { name: string; value: number; method: string }[];
  recentPayments: any[];
  membersWithoutChip: MemberWithProfile[];
}

async function getAdminAuthHeaders(): Promise<HeadersInit> {
  const { data } = await supabase.auth.getSession();
  const token = data.session?.access_token;
  return {
    'Content-Type': 'application/json',
    ...(token ? { Authorization: `Bearer ${token}` } : {})
  };
}

export const adminRepository = {
  async getMembers(withoutChip?: boolean): Promise<MemberWithProfile[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const queryParam = withoutChip ? '?without_chip=true' : '';
    const response = await fetch(`${apiUrl}/admin/members${queryParam}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener miembros');
    }

    const data = await response.json();
    return (data.members || []) as MemberWithProfile[];
  },

  async getMembersPaginated(filters: MembersPageFilters): Promise<MembersPageResponse> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const params = new URLSearchParams();
    if (filters.search) params.set('search', filters.search);
    if (filters.status_filter) params.set('status_filter', filters.status_filter);
    params.set('page', String(filters.page));
    params.set('page_size', String(filters.page_size ?? 50));

    const response = await fetch(`${apiUrl}/admin/members?${params.toString()}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener miembros');
    }

    return (await response.json()) as MembersPageResponse;
  },

  async searchMembersAndProfiles(query: string): Promise<SearchResult[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/search?q=${encodeURIComponent(query)}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al buscar miembros');
    }

    const result = await response.json();
    return (result.results || []) as SearchResult[];
  },

  async createMember(data: CreateMemberData): Promise<Member> {
    // Obtener la sesión activa para mandar el token de autorización JWT
    const { data: sessionData } = await supabase.auth.getSession();
    const token = sessionData.session?.access_token;

    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const response = await fetch(`${apiUrl}/admin/members/create`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      },
      body: JSON.stringify(data)
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al registrar miembro en el servidor.');
    }

    const createdMember = await response.json();
    return createdMember as Member;
  },

  async updateMember(id: string, data: UpdateMemberData): Promise<Member> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/${id}`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({
        status: data.status,
        plan: data.plan,
        end_date: data.end_date,
        start_date: data.start_date,
        card_no: data.card_no,
        zkteco_user_id: data.zkteco_user_id,
        full_name: data.fullName,
        email: data.email,
        phone: data.phone,
      }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar miembro');
    }

    const detail = await this.getMemberDetail(id);
    return detail.member;
  },

  async suspendMember(id: string): Promise<void> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/${id}/suspend`, {
      method: 'PUT',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al suspender miembro');
    }
  },

  async getMemberWithProfile(memberId: string): Promise<MemberWithProfile> {
    const detail = await this.getMemberDetail(memberId);
    return detail.member;
  },


  async registerManualPayment(data: ManualPaymentData): Promise<ManualPaymentResult> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/${data.member_id}/payments`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        amount: data.amount,
        method: data.method,
        plan: data.plan,
        ...(data.profile_id ? { profile_id: data.profile_id } : {}),
        ...(data.start_date ? { start_date: data.start_date } : {}),
        ...(data.end_date ? { end_date: data.end_date } : {}),
        ...(data.initial_days_used !== undefined && data.initial_days_used !== null ? { initial_days_used: data.initial_days_used } : {}),
        ...(data.splits && data.splits.length > 0 ? { splits: data.splits } : {}),
      }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al registrar el pago');
    }

    const resData = await response.json();
    return {
      id: resData.payment_id,
      member_id: data.member_id,
      amount: data.amount,
      method: data.method,
      plan: data.plan,
      status: 'confirmed',
      plan_start_date: resData.plan_start_date ?? null,
      plan_end_date: resData.plan_end_date ?? null,
      is_future_activation: resData.is_future_activation ?? false,
      current_access_active: resData.current_access_active ?? false,
      current_access_until: resData.current_access_until ?? null,
    } as ManualPaymentResult;
  },

  registerPayment(data: ManualPaymentData): Promise<ManualPaymentResult> {
    return this.registerManualPayment(data);
  },

  async updateScheduledPayment(paymentId: string, startDate: string, endDate: string): Promise<{ plan_start_date: string; plan_end_date: string }> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/payments/${paymentId}/schedule`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({ start_date: startDate, end_date: endDate }),
    });
    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar la fecha programada');
    }
    return response.json();
  },

  async registerGroupPayment(data: RegisterGroupPaymentData): Promise<{ status: string; total_members: number; price_per_person: number; total_amount: number }> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/group-payment`, {
      method: 'POST',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al registrar el pago grupal');
    }

    return await response.json();
  },

  async getPayments(): Promise<any[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/payments`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener pagos');
    }

    const data = await response.json();
    return (data.payments || []) as any[];
  },

  async getPaymentsPaginated(filters: PaymentsPageFilters): Promise<PaymentsPageResponse> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const params = new URLSearchParams();
    if (filters.method) params.set('method', filters.method);
    if (filters.date_from) params.set('date_from', filters.date_from);
    if (filters.date_to) params.set('date_to', filters.date_to);
    params.set('page', String(filters.page));
    params.set('page_size', String(filters.page_size ?? 50));

    const response = await fetch(`${apiUrl}/admin/payments?${params.toString()}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener pagos');
    }

    return (await response.json()) as PaymentsPageResponse;
  },

  async getAccessLogs(filters: AccessLogsFilters): Promise<AccessLogsResponse> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const params = new URLSearchParams();
    if (filters.card_no) params.set('card_no', filters.card_no);
    if (filters.name) params.set('name', filters.name);
    if (filters.event_type) params.set('event_type', filters.event_type);
    if (filters.date_from) params.set('date_from', filters.date_from);
    if (filters.date_to) params.set('date_to', filters.date_to);
    params.set('page', String(filters.page ?? 1));
    params.set('page_size', String(filters.page_size ?? 50));

    const response = await fetch(`${apiUrl}/admin/access-logs?${params.toString()}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener el registro de ingresos');
    }

    return (await response.json()) as AccessLogsResponse;
  },

  async getMemberDetail(memberId: string): Promise<MemberDetail> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/members/${memberId}`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener detalle del miembro');
    }

    const data = await response.json();
    return {
      member: data.member as MemberWithProfile,
      payments: (data.payments || []) as Payment[],
      dayPass: (data.day_pass || data.dayPass || null) as MemberDayPass | null,
    };
  },

  async updateMemberInfo(
    _memberId: string,
    profileId: string,
    data: { fullName: string; email: string; phone?: string | null }
  ): Promise<void> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/profiles/${profileId}`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({
        full_name: data.fullName,
        email: data.email,
        phone: data.phone,
      }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar perfil del miembro');
    }
  },

  async getPlans(): Promise<Plan[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/plans`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener planes');
    }

    const data = await response.json();
    return (data.plans || []) as Plan[];
  },

  async updatePlan(id: string, data: Partial<Plan>): Promise<Plan> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/plans/${id}`, {
      method: 'PUT',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar plan');
    }

    const resData = await response.json();
    return (resData.plan || { id, ...data }) as Plan;
  },

  async createPlan(data: Omit<Plan, 'id' | 'created_at'>): Promise<Plan> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/plans`, {
      method: 'POST',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al crear plan');
    }

    const resData = await response.json();
    return resData.plan as Plan;
  },

  async getGymConfig(): Promise<GymConfig> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const response = await fetch(`${apiUrl}/gym/config`, {
      method: 'GET',
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener configuración');
    }

    return (await response.json()) as GymConfig;
  },

  async updateGymConfig(data: Partial<GymConfig>): Promise<GymConfig> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/gym/config`, {
      method: 'PUT',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar configuración');
    }

    const resData = await response.json();
    return (resData.config || await this.getGymConfig()) as GymConfig;
  },

  async getGroupPricing(): Promise<PlanGroupPricing[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/group-pricing`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener precios grupales');
    }

    const data = await response.json();
    return (data.pricing || []) as PlanGroupPricing[];
  },

  async updateGroupPricing(id: string, data: Partial<PlanGroupPricing>): Promise<PlanGroupPricing> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/group-pricing/${id}`, {
      method: 'PUT',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar precio grupal');
    }

    const resData = await response.json();
    return (resData.pricing || { id, ...data }) as PlanGroupPricing;
  },

  async createGroupPricing(data: Omit<PlanGroupPricing, 'id' | 'created_at'>): Promise<PlanGroupPricing> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/group-pricing`, {
      method: 'POST',
      headers,
      body: JSON.stringify(data),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al crear precio grupal');
    }

    const resData = await response.json();
    return resData.pricing as PlanGroupPricing;
  },

  async getCommunications(): Promise<any[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/communications`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener historial de comunicados');
    }

    const data = await response.json();
    return (data.communications || []) as any[];
  },

  async sendCommunication(subject: string, body: string, recipientType: string): Promise<any> {
    const { data: sessionData } = await supabase.auth.getSession();
    const token = sessionData.session?.access_token;

    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const response = await fetch(`${apiUrl}/admin/send-communication`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      },
      body: JSON.stringify({
        subject,
        body,
        recipient_type: recipientType
      })
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al enviar comunicado');
    }

    return response.json();
  },

  async getAllUsers(): Promise<Profile[]> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/users`, {
      method: 'GET',
      headers,
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al obtener usuarios');
    }

    const data = await response.json();
    return (data.users || []) as Profile[];
  },

  async updateUserRole(profileId: string, newRole: UserRole): Promise<void> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const headers = await getAdminAuthHeaders();
    const response = await fetch(`${apiUrl}/admin/profiles/${profileId}/role`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({ role: newRole }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar el rol');
    }
  },

  async assignChip(data: AssignChipData): Promise<any> {
    const { data: sessionData } = await supabase.auth.getSession();
    const token = sessionData.session?.access_token;

    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const response = await fetch(`${apiUrl}/admin/assign-chip`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      },
      body: JSON.stringify({
        member_id: data.member_id,
        card_no: data.card_no,
        full_name: data.full_name,
        sn: data.sn || 'AJYX215160006'
      })
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al asignar chip en el servidor.');
    }

    return response.json();
  },

  async updateMemberDayPass(memberId: string, daysUsed: number): Promise<void> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const { data: sessionData } = await supabase.auth.getSession();
    const token = sessionData.session?.access_token;
    
    const response = await fetch(`${apiUrl}/admin/members/${memberId}/day-pass`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      },
      body: JSON.stringify({ days_used: daysUsed }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al actualizar días consumidos');
    }
  },

  async correctPaymentPlan(paymentId: string, plan: string, amount?: number): Promise<void> {
    const apiUrl = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    const { data: sessionData } = await supabase.auth.getSession();
    const token = sessionData.session?.access_token;

    const body: { plan: string; amount?: number } = { plan };
    if (amount !== undefined) body.amount = amount;

    const response = await fetch(`${apiUrl}/admin/payments/${paymentId}/correct-plan`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {})
      },
      body: JSON.stringify(body),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || 'Error al corregir el plan del pago');
    }
  }
};
