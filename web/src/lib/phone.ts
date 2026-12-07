// How the API masks a recipient (api/whatsapp.py mask_phone): all but the last 4 digits hidden; 4 or fewer, all.
export function maskPhone(phone: string): string {
  return phone.length > 4 ? `******${phone.slice(-4)}` : "****";
}
