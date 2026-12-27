/** Pagination metadata returned by paginated endpoints */
export interface PaginationMeta {
  total: number;
  limit: number;
  offset: number;
  returned?: number;
  has_more?: boolean;
}

export interface LoginResponse {
  success: boolean;
  username?: string;
  error?: string;
}

export interface LogoutResponse {
  success: boolean;
  error?: string;
}

export interface SessionResponse {
  success: boolean;
  authenticated: boolean;
  username?: string;
}
