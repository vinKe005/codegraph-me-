# Analyze a local structural + lineage snapshot. R packages are loaded offline.
suppressPackageStartupMessages({
  library(igraph)
  library(jsonlite)
  library(ggplot2)
})

directory <- commandArgs(trailingOnly = TRUE)[1L]
input <- fromJSON(file.path(directory, "input.json"))
vertices <- data.frame(id = character(), name = character(), path = character(),
                       language = character(), field_churn = integer())
if (length(input$nodes) > 0L) {
  vertices <- input$nodes
  for (field in c("path", "language", "field_churn")) {
    if (is.null(vertices[[field]])) vertices[[field]] <- NA
  }
}

weights <- c(calls = 1, imports = 0.7, references = 0.5, contains = 0.25,
             defines = 0.6, serialize = 1.2, read = 1.2, write = 1.2,
             transform = 1.5, model = 1.5)
edges <- data.frame(source = character(), target = character(), weight = numeric())
if (length(input$edges) > 0L) {
  edges <- input$edges[c("source", "target", "kind")]
  edges$weight <- unname(weights[edges$kind])
  edges$weight[is.na(edges$weight)] <- 0.5
  edges <- edges[edges$source %in% vertices$id & edges$target %in% vertices$id &
                   edges$source != edges$target, ]
  if (nrow(edges) > 0L) {
    edges <- aggregate(weight ~ source + target, edges, max)
  }
}
graph <- graph_from_data_frame(edges[c("source", "target", "weight")],
                               directed = TRUE, vertices = vertices["id"])
normalize <- function(x) {
  maximum <- max(0, x)
  if (maximum > 0) x / maximum else x * 0
}
lookup <- function(values, paths) {
  result <- as.integer(unlist(values)[match(paths, names(values))])
  if (length(result) == 0L) result <- rep(0L, length(paths))
  result[is.na(result)] <- 0L
  result
}
churn <- lookup(input$file_churn, vertices$path)
field_churn <- !is.na(vertices$field_churn)
churn[field_churn] <- vertices$field_churn[field_churn]
cochange <- lookup(input$cochange_degree, vertices$path)
ranks <- data.frame(id = character(), score = numeric(), risk = character(),
                    betweenness = numeric(), pagerank = numeric(), fan_in = integer(),
                    fan_out = integer(), churn = integer(), cochange_degree = integer())
if (vcount(graph) > 0L) {
  strength <- E(graph)$weight
  distance <- if (length(strength)) 1 / strength else NULL
  between <- betweenness(graph, directed = TRUE, weights = distance)
  rank <- page_rank(graph, directed = TRUE, weights = strength)$vector

  datasets <- vertices$id[which(vertices$kind == "dataset_column")]
  producers <- edges[edges$target %in% datasets, c("source", "target")]
  consumers <- edges[edges$source %in% datasets, c("source", "target")]
  through_data <- merge(producers, consumers, by.x = "target", by.y = "source")
  projected <- unique(rbind(edges[c("source", "target")], through_data[c("source", "target")]))
  source_language <- vertices$language[match(projected$source, vertices$id)]
  target_language <- vertices$language[match(projected$target, vertices$id)]
  cross <- which(!is.na(source_language) & !is.na(target_language) &
                   source_language != target_language)
  fan_in <- tabulate(match(projected$target[cross], vertices$id), nbins = vcount(graph))
  fan_out <- tabulate(match(projected$source[cross], vertices$id), nbins = vcount(graph))

  score <- 0.30 * normalize(between) + 0.20 * normalize(rank) +
    0.15 * normalize(fan_in + fan_out) + 0.25 * normalize(churn) +
    0.10 * normalize(cochange)
  ranks <- data.frame(id = vertices$id, score = score,
                      risk = ifelse(score >= 0.65, "Crítico", ifelse(score >= 0.35, "Médio", "Baixo")),
                      betweenness = between, pagerank = rank, fan_in = fan_in, fan_out = fan_out,
                      churn = churn, cochange_degree = cochange)
}
write_json(ranks, file.path(directory, "risk.json"), digits = NA)
top <- head(ranks[order(-ranks$score, ranks$id), ], 20L)
top$label <- make.unique(as.character(vertices$name[match(top$id, vertices$id)]))
plot <- ggplot(top, aes(x = score, y = reorder(label, score), fill = risk)) +
  geom_col() + scale_x_continuous(limits = c(0, 1)) +
  labs(title = "CodeGraph hybrid hotspots", x = "Risk score", y = NULL, fill = "Risk") +
  theme_minimal()
ggsave(file.path(directory, "hotspots.png"), plot, width = 9, height = 6, dpi = 140)
