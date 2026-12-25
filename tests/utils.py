from django.utils.text import slugify

title = "How to move to Texas"
slugtext = slugify(title)
print(slugtext)
