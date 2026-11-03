from django.db import models


class System(models.Model):
    name = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TableName(models.Model):
    system = models.ForeignKey(System, on_delete=models.CASCADE, related_name="tables")
    name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["system", "name"], name="unique_table_per_system")
        ]

    def __str__(self):
        return f"{self.system}.{self.name}"
