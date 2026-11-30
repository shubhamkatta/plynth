import type { HttpClient } from "../http.js";
import type { CreateProductRequest, Product, UpdateProductRequest, Invite, InviteListItem, InviteStatus, ProspectInviteCreateRequest } from "../types.js";

export class ProductsResource {
  constructor(private readonly http: HttpClient) {}

  /**
   * Mint a PROSPECT invite: the invitee gets their own new tenant on accept.
   * Platform-admin token, not a user JWT.
   *
   * Pass `send_email: false` to get the link back without emailing it — which
   * is how invites are delivered while SES is still in the sandbox.
   */
  async createInvite(
    slug: string,
    req: ProspectInviteCreateRequest
  ): Promise<Invite> {
    return this.http.request<Invite>({
      method: "POST",
      path: `/api/v1/admin/products/${slug}/invites`,
      body: req,
      asPlatformAdmin: true,
      idempotent: true,
    });
  }

  /**
   * Every invite for a product, newest first, each with a derived `status`.
   *
   * This is how an invite-only product is run: `{ status: "pending" }` lists
   * the people who were approved but have not signed up yet. Read-only, and
   * the token is never returned.
   */
  async listInvites(
    slug: string,
    opts: { status?: InviteStatus } = {}
  ): Promise<InviteListItem[]> {
    return this.http.request<InviteListItem[]>({
      method: "GET",
      path: `/api/v1/admin/products/${slug}/invites`,
      query: opts.status ? { status: opts.status } : undefined,
      asPlatformAdmin: true,
    });
  }

  async list(): Promise<Product[]> {
    return this.http.request<Product[]>({
      method: "GET",
      path: "/api/v1/admin/products",
      asPlatformAdmin: true,
    });
  }

  async create(req: CreateProductRequest): Promise<Product> {
    return this.http.request<Product>({
      method: "POST",
      path: "/api/v1/admin/products",
      body: req,
      asPlatformAdmin: true,
      idempotent: true,
    });
  }

  async update(slug: string, req: UpdateProductRequest): Promise<Product> {
    return this.http.request<Product>({
      method: "PATCH",
      path: `/api/v1/admin/products/${slug}`,
      body: req,
      asPlatformAdmin: true,
      idempotent: true,
    });
  }
}
