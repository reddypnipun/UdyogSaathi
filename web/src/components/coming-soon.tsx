export function ComingSoon({ title, task }: { title: string; task: string }) {
  return (
    <div>
      <h1 className="text-3xl font-bold mb-2">{title}</h1>
      <p className="text-muted-foreground">Coming in {task}.</p>
    </div>
  );
}
