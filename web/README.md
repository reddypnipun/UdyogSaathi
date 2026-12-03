# web/ - owner dashboard (OWNER: Priyanshu)

Create the app here on Day 1 (Y1.2):

    cd web
    npx create-next-app@latest . --ts --tailwind --app --eslint --src-dir --no-import-alias
    npx shadcn@latest init

Keep `web/mock/*.json`: they are the contract shapes. Screens read the API at `NEXT_PUBLIC_API_URL`
(default http://localhost:8000) and fall back to these mocks when `NEXT_PUBLIC_USE_MOCKS=1`.

Screens (in demo order): Agent activity (trace), Approvals inbox, Rate book, Enquiry costing, Settings.
