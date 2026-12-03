// Generated with python -m app.openapi_client.

export type FinancialRecordOut = {
  id: number;
  invoice_id: number | null;
  panel_key: string;
  reseller_name: string;
  reseller_admin_uuid: string;
  period_label: string;
  usage_gb: number;
  price_per_gb: number;
  amount_toman: number;
  status: string;
  paid_at: string | null;
  txid: string | null;
  created_at: string;
};

export type InvoiceBrief = {
  id: number;
  period?: string | null;
  amount_toman?: number;
  equiv?: string;
};

export type InvoiceDetail = {
  id: number;
  number?: string;
  reseller_id: number;
  reseller_name: string;
  reseller_chat_id?: number | null;
  reseller_username?: string | null;
  panel_id: number;
  panel_key: string;
  period_label: string;
  period_start: string;
  period_end: string;
  usage_gb: number;
  users_count: number;
  price_per_gb: number;
  amount_toman: number;
  base_amount_toman?: number;
  min_sale_toman?: number;
  floor_applied?: boolean;
  status: string;
  display_status?: string | null;
  financial_status?: string | null;
  message_delivery?: string | null;
  content_version?: number;
  delivered_version?: number | null;
  last_delivered_at?: string | null;
  sent_at: string | null;
  issued_at?: string | null;
  collection_started_at?: string | null;
  due_on?: string | null;
  enforcement_on?: string | null;
  telegram_delivery_status?: string | null;
  delivery_attempted_at?: string | null;
  legacy_recovered_at?: string | null;
  reseller_access_state?: string | null;
  registration_deadline_at?: string | null;
  registration_blocked?: boolean;
  paid_at: string | null;
  deferred_until?: string | null;
  defer_note?: string | null;
  created_at: string | null;
  lines?: Array<InvoiceLineOut>;
};

export type InvoiceLineOut = {
  end_user_uuid: string;
  name: string;
  start_date: string | null;
  usage_gb: number;
  added_by_uuid: string | null;
  sub_reseller_name?: string;
};

export type InvoiceOut = {
  id: number;
  number?: string;
  reseller_id: number;
  reseller_name: string;
  reseller_chat_id?: number | null;
  reseller_username?: string | null;
  panel_id: number;
  panel_key: string;
  period_label: string;
  period_start: string;
  period_end: string;
  usage_gb: number;
  users_count: number;
  price_per_gb: number;
  amount_toman: number;
  base_amount_toman?: number;
  min_sale_toman?: number;
  floor_applied?: boolean;
  status: string;
  display_status?: string | null;
  financial_status?: string | null;
  message_delivery?: string | null;
  content_version?: number;
  delivered_version?: number | null;
  last_delivered_at?: string | null;
  sent_at: string | null;
  issued_at?: string | null;
  collection_started_at?: string | null;
  due_on?: string | null;
  enforcement_on?: string | null;
  telegram_delivery_status?: string | null;
  delivery_attempted_at?: string | null;
  legacy_recovered_at?: string | null;
  reseller_access_state?: string | null;
  registration_deadline_at?: string | null;
  registration_blocked?: boolean;
  paid_at: string | null;
  deferred_until?: string | null;
  defer_note?: string | null;
  created_at: string | null;
};

export type PaymentOut = {
  id: number;
  number?: string;
  reseller_id: number;
  reseller_name: string | null;
  reseller_chat_id?: number | null;
  reseller_username?: string | null;
  invoice_id: number | null;
  invoice_period?: string | null;
  invoice_amount_toman?: number;
  invoice_equiv?: string;
  invoices?: Array<InvoiceBrief>;
  invoice_ids?: Array<number>;
  invoice_count?: number;
  submitted_amount_toman?: number | null;
  total_amount_toman?: number;
  method: string;
  status: string;
  chain: string;
  txid: string | null;
  from_address: string | null;
  to_address: string | null;
  amount_usdt: number;
  confirmations: number;
  verified_at: string | null;
  created_at: string | null;
  note: string | null;
  has_proof?: boolean;
};

export type PaymentQuoteInvoice = {
  id: number;
  number: string;
  period_label: string;
  amount_toman: number;
  amount_usdt: number;
};

export type PortalDailySales = {
  day: number;
  date: string;
  amount_toman: number;
};

export type PortalEstimate = {
  amount_toman: number;
  gb: number;
  users: number;
};

export type PortalInvoice = {
  id: number;
  number: string;
  period_label: string;
  amount_toman: number;
  panel_key: string;
  usage_gb: number;
  status: string;
  display_status: string;
  financial_status: string;
  message_delivery: string;
  content_version: number;
  delivered_version: number | null;
  last_delivered_at: string | null;
  issued_at: string | null;
  due_on: string | null;
  enforcement_on: string | null;
  owed: boolean;
  deferred_until: string | null;
  created_at: string | null;
};

export type PortalMonthlySales = {
  label: string;
  amount_toman: number;
  gb: number;
  new_services: number;
};

export type PortalOutstanding = {
  amount_toman: number;
  count: number;
};

export type PortalPayment = {
  id: number;
  number: string;
  method: string;
  status: string;
  chain: string;
  txid: string | null;
  amount_toman: number;
  invoice_period: string | null;
  invoice_count: number;
  has_proof: boolean;
  created_at: string | null;
  verified_at: string | null;
};

export type PortalPaymentMethods = {
  usdt: boolean;
  card: boolean;
  ton: boolean;
  avax: boolean;
  screenshot: boolean;
  wallet: string;
  card_number: string;
  card_holder: string;
  ton_address: string;
  avax_address: string;
  amount_ton: number | null;
  amount_avax: number | null;
};

export type PortalPaymentOptions = {
  invoice: PaymentQuoteInvoice;
  methods: PortalPaymentMethods;
  payable: boolean;
  pending: boolean;
};

export type PortalPaymentOptionsAll = {
  invoices: Array<PaymentQuoteInvoice>;
  invoice_ids: Array<number>;
  count: number;
  total_amount_toman: number;
  total_amount_usdt: number;
  methods: PortalPaymentMethods;
};

export type PortalPaymentSubmission = {
  status: string;
  message: string;
  number: string | null;
  auto_confirmed?: boolean | null;
};

export type PortalResellerEstimate = {
  amount_toman: number;
  gb: number;
  users: number;
  id: number;
  name: string;
  panel_key: string;
};

export type PortalSalesComparison = {
  current_toman: number;
  previous_toman: number;
  delta_pct: number | null;
};

export type PortalSalesHistory = {
  months: Array<PortalMonthlySales>;
  summary: PortalSalesComparison;
};

export type PortalSummary = {
  period: string;
  estimate: PortalEstimate;
  per_reseller: Array<PortalResellerEstimate>;
  outstanding: PortalOutstanding;
  reseller_count: number;
  trend: Array<PortalDailySales>;
};
