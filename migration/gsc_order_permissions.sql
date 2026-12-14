-- Apply after creating the gscworld_order_writer login and the command receipt table.
GRANT USAGE ON SCHEMA public TO gscworld_order_writer;
GRANT SELECT ON public.shops, public.products, public.product_aliases, public.orders,
    public.order_items, public.order_payments, public.company_transactions, public.gsc_order_command
    TO gscworld_order_writer;
GRANT INSERT ON public.orders, public.gsc_order_command TO gscworld_order_writer;
GRANT UPDATE (display_number, total_amount, payment_status, updated_at) ON public.orders TO gscworld_order_writer;
GRANT INSERT, UPDATE, DELETE ON public.order_items, public.company_transactions TO gscworld_order_writer;
GRANT USAGE ON SEQUENCE public.orders_id_seq, public.order_items_id_seq, public.company_transactions_id_seq
    TO gscworld_order_writer;
